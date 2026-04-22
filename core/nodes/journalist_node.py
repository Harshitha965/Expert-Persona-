"""
core/nodes/journalist_node.py

STEP 2 — Adaptive Interviewer (AI Journalist)

Takes the behavioral hypotheses from the Ingestion Node and runs a
structured, multi-turn internal dialogue to validate and deepen them.

The journalist generates scenario-based questions derived from the hypotheses,
then answers them using the document corpus as ground truth. This surfaces
the WHY behind the WHAT — the implicit knowledge that raw document scanning misses.

Input:  ExtractionState with behavioral_hypotheses[] populated
Output: ExtractionState with journalist_findings{} fully populated

Rule: This node must never import from adapters/ or runtime/
"""

import json
import logging
from typing import TYPE_CHECKING

from core.schemas import ExtractionState

if TYPE_CHECKING:
    from core.providers.base_llm import BaseLLMProvider
    from adapters.base_adapter import DomainAdapter

logger = logging.getLogger(__name__)


QUESTION_GENERATION_PROMPT = """You are an AI Journalist building a precise profile of an expert.

You have been given behavioral hypotheses extracted from this expert's documents.
Your job is to generate 8-12 targeted scenario-based questions to validate and deepen these hypotheses.

Domain context: {domain_context}

The questions must:
1. Present a SPECIFIC scenario relevant to this expert's domain
2. Test a specific hypothesis (reference the hypothesis)
3. Reveal the REASONING behind decisions, not just the decision
4. Include 2-3 "boundary questions" — scenarios the expert likely CANNOT or WOULD NOT handle

Behavioral hypotheses to probe:
{hypotheses}

Output ONLY valid JSON:
{{
    "validation_questions": [
        {{
            "question": "Specific scenario question...",
            "tests_hypothesis": "Which hypothesis this validates",
            "expected_reveal": "What reasoning pattern this should surface"
        }}
    ],
    "boundary_questions": [
        {{
            "question": "Edge scenario the expert likely won't handle...",
            "boundary_area": "What knowledge gap this probes"
        }}
    ]
}}"""


ANSWER_SYNTHESIS_PROMPT = """You are synthesizing an expert's responses based on their documented work.

You have access to this expert's full document corpus. For each question, answer AS IF you are the expert,
drawing ONLY from evidence in their documents. Do not invent knowledge not evidenced in the documents.

If a question asks about something NOT covered in the documents, explicitly state:
"OUTSIDE SCOPE: I would defer this to [relevant person/resource]"

Domain rules for this expert:
{domain_rules}

Documents (expert's knowledge corpus):
{corpus}

Questions to answer:
{questions}

Output ONLY valid JSON:
{{
    "answered_questions": [
        {{
            "question": "The question asked",
            "answer": "The expert's answer grounded in documents",
            "confidence": "high | medium | low",
            "evidence_source": "Which document/section supports this",
            "is_outside_scope": false
        }}
    ],
    "confirmed_heuristics": [
        {{
            "trigger": "When situation X occurs...",
            "decision": "The expert typically does Y...",
            "reasoning": "Because of Z (cite evidence)"
        }}
    ],
    "confirmed_drop_zones": [
        "Specific topic/scenario the expert deferred or couldn't answer"
    ],
    "communication_style": {{
        "tone": ["list", "of", "tone", "descriptors"],
        "verbosity": "concise | detailed | adaptive",
        "preferred_framing": "How the expert typically frames their responses"
    }}
}}"""


def journalist_node(
    state: ExtractionState,
    llm: "BaseLLMProvider",
    adapter: "DomainAdapter",
) -> ExtractionState:
    """
    Adaptive Interviewer node — generates and answers scenario questions
    to validate hypotheses and surface implicit reasoning.
    Uses the smaller/faster LLM (e.g., Llama 3.1 8B).
    """
    logger.info(f"[JournalistNode] Starting adaptive interview for expert: {state['expert_id']}")

    hypotheses = state.get("behavioral_hypotheses", [])
    documents = state.get("documents", [])
    existing_findings = state.get("journalist_findings", {})

    if not hypotheses:
        return {**state, "error": "JournalistNode: No hypotheses to work from."}

    # Rebuild corpus for answering questions
    corpus = "\n\n".join([
        f"[{doc.get('source', 'unknown')}]\n{doc.get('content', '')}"
        for doc in documents
    ])

    # ── ROUND 1: Generate scenario questions ─────────────────────────────────
    logger.info(f"[JournalistNode] Generating scenario questions from "
                f"{len(hypotheses)} hypotheses")

    hypotheses_text = "\n".join(f"- {h}" for h in hypotheses)

    try:
        question_response = llm.chat(
            messages=[
                {
                    "role": "system",
                    "content": QUESTION_GENERATION_PROMPT.format(
                        domain_context=adapter.get_extraction_context(),
                        hypotheses=hypotheses_text,
                    ),
                },
                {"role": "user", "content": "Generate the interview questions."},
            ],
            temperature=0.4,
            max_tokens=3000,
        )
        questions_data = json.loads(question_response)

    except (json.JSONDecodeError, Exception) as e:
        logger.error(f"[JournalistNode] Question generation failed: {e}")
        return {**state, "error": f"JournalistNode question generation error: {str(e)}"}

    # ── ROUND 2: Answer the questions from document evidence ──────────────────
    all_questions = (
        questions_data.get("validation_questions", []) +
        questions_data.get("boundary_questions", [])
    )

    logger.info(f"[JournalistNode] Synthesising answers for "
                f"{len(all_questions)} questions")

    try:
        answer_response = llm.chat(
            messages=[
                {
                    "role": "system",
                    "content": ANSWER_SYNTHESIS_PROMPT.format(
                        domain_rules=adapter.get_immutable_rules(),
                        corpus=corpus[:12000],  # Respect context window limits
                        questions=json.dumps(all_questions, indent=2),
                    ),
                },
                {"role": "user", "content": "Synthesise answers from the expert's documents."},
            ],
            temperature=0.3,
            max_tokens=4096,
        )
        synthesis = json.loads(answer_response)

    except (json.JSONDecodeError, Exception) as e:
        logger.error(f"[JournalistNode] Answer synthesis failed: {e}")
        return {**state, "error": f"JournalistNode answer synthesis error: {str(e)}"}

    # Merge preliminary drop zones from ingestion with journalist-confirmed ones
    preliminary_drops = existing_findings.get("preliminary_drop_zones", [])
    confirmed_drops = synthesis.get("confirmed_drop_zones", [])
    all_drop_zones = list(set(preliminary_drops + confirmed_drops))

    journalist_findings = {
        "confirmed_heuristics": synthesis.get("confirmed_heuristics", []),
        "confirmed_drop_zones": all_drop_zones,
        "communication_style": synthesis.get("communication_style", {}),
        "answered_questions": synthesis.get("answered_questions", []),
    }

    logger.info(
        f"[JournalistNode] Complete. "
        f"Heuristics: {len(journalist_findings['confirmed_heuristics'])}, "
        f"Drop zones: {len(all_drop_zones)}"
    )

    return {**state, "journalist_findings": journalist_findings}
