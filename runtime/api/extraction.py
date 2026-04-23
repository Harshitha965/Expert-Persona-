"""
runtime/api/extraction.py

Extraction API endpoints.

POST /extract/start   — Start a new persona extraction run
GET  /extract/{id}/status — Check progress of a running extraction
GET  /extract/{id}/manifest — Retrieve the completed PersonaManifest
"""

import os
import json
import logging
import uuid
import shutil
from typing import Optional, List

from fastapi import APIRouter, BackgroundTasks, HTTPException, UploadFile, File, Form
from pydantic import BaseModel

from core.graph import build_extraction_graph, create_initial_state
from langgraph.checkpoint.memory import MemorySaver

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/extract", tags=["Extraction"])

# Job Store Persistence
JOBS_FILE = "data/jobs.json"

def _load_jobs() -> dict:
    """Load jobs from disk if available."""
    if not os.path.exists(JOBS_FILE):
        return {}
    try:
        with open(JOBS_FILE, "r") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Failed to load jobs: {e}")
        return {}

def _save_jobs(jobs: dict):
    """Save jobs to disk."""
    try:
        os.makedirs(os.path.dirname(JOBS_FILE), exist_ok=True)
        with open(JOBS_FILE, "w") as f:
            json.dump(jobs, f, indent=2)
    except Exception as e:
        logger.error(f"Failed to save jobs: {e}")

def get_all_jobs() -> dict:
    """Return all jobs, refreshing from disk to ensure real-time queue updates."""
    return _load_jobs()

_jobs_cache: dict = _load_jobs()


# ── Request / Response models ─────────────────────────────────────────────────

class ExtractionRequest(BaseModel):
    expert_id: str
    expert_name: Optional[str] = None
    expert_role: Optional[str] = None
    reader_type: str = "filesystem"          # "filesystem" | "api"
    reader_config: dict = {}                 # e.g. {"base_dir": "d:/data"}


class ExtractionJob(BaseModel):
    job_id: str
    expert_id: str
    status: str                              # "pending" | "running" | "complete" | "failed"
    current_node: Optional[str] = None
    error: Optional[str] = None
    manifest_available: bool = False


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/{expert_id}/upload")
async def upload_expert_documents(
    expert_id: str,
    folder: str = Form(...), # "knowledge_hub" or "master_cases"
    files: List[UploadFile] = File(...)
):
    """Upload documents to the expert's data directory."""
    if folder not in ["knowledge_hub", "master_cases"]:
        raise HTTPException(status_code=400, detail="Invalid folder type. Must be knowledge_hub or master_cases")

    target_dir = os.path.join("data", expert_id, folder)
    os.makedirs(target_dir, exist_ok=True)

    uploaded_files = []
    for file in files:
        file_path = os.path.join(target_dir, file.filename)
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        uploaded_files.append(file.filename)

    logger.info(f"[ExtractionAPI] Uploaded {len(uploaded_files)} files to {expert_id}/{folder}")
    return {"message": "Success", "files": uploaded_files}


@router.post("/start", response_model=ExtractionJob)
async def start_extraction(
    request: ExtractionRequest,
    background_tasks: BackgroundTasks,
):
    """
    Start a new persona extraction run for the given expert.
    The extraction runs asynchronously — poll /extract/{job_id}/status to track.
    """
    job_id = str(uuid.uuid4())
    jobs = get_all_jobs()

    jobs[job_id] = {
        "job_id": job_id,
        "expert_id": request.expert_id,
        "status": "pending",
        "current_node": None,
        "error": None,
        "final_manifest": None,
        "final_prompt": None,
        "compilation_issues": [],
    }

    _save_jobs(jobs)

    background_tasks.add_task(
        _run_extraction,
        job_id=job_id,
        request=request,
    )

    logger.info(f"[ExtractionAPI] Job {job_id} queued for expert: {request.expert_id}")

    return ExtractionJob(
        job_id=job_id,
        expert_id=request.expert_id,
        status="pending",
    )


@router.get("/{job_id}/status", response_model=ExtractionJob)
async def get_extraction_status(job_id: str):
    """Poll the status of an ongoing or completed extraction job."""
    jobs = get_all_jobs()
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    return ExtractionJob(
        job_id=job["job_id"],
        expert_id=job["expert_id"],
        status=job["status"],
        current_node=job.get("current_node"),
        error=job.get("error"),
        manifest_available=job.get("final_manifest") is not None,
    )


@router.get("/{job_id}/manifest")
async def get_manifest(job_id: str):
    """
    Retrieve the completed PersonaManifest for a finished extraction job.
    Only available when status = 'complete'.
    """
    jobs = get_all_jobs()
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    if job["status"] != "complete":
        raise HTTPException(
            status_code=400,
            detail=f"Manifest not ready. Current status: {job['status']}"
        )

    return {
        "manifest": json.loads(job["final_manifest"]),
        "prompt": job.get("final_prompt"),
        "compilation_issues": job.get("compilation_issues", []),
        "shadow_approved": False,
    }


class ExpertAnswer(BaseModel):
    question_index: int
    answer: str
    confidence: str
    is_outside_scope: Optional[bool] = False

class AnswersRequest(BaseModel):
    answers: List[ExpertAnswer]


@router.get("/{job_id}/questions")
async def get_questions(job_id: str):
    """Retrieve the generated questions for the expert to answer."""
    jobs = get_all_jobs()
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    if job["status"] != "awaiting_answers":
        raise HTTPException(
            status_code=400,
            detail=f"Questions not ready. Current status: {job['status']}"
        )
    
    # In a real database, we'd retrieve the state from Postgres checkpointer.
    # Here we are relying on the background task saving it to the job object.
    return {
        "questions": job.get("generated_questions", [])
    }


@router.post("/{job_id}/answers")
async def submit_answers(job_id: str, request: AnswersRequest, background_tasks: BackgroundTasks):
    """Submit manual answers and resume the extraction pipeline."""
    jobs = get_all_jobs()
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    if job["status"] != "awaiting_answers":
        raise HTTPException(status_code=400, detail="Job is not waiting for answers.")

    job["status"] = "processing_answers"
    job["expert_answers"] = [a.model_dump() for a in request.answers]
    _save_jobs(jobs)

    background_tasks.add_task(
        _resume_extraction,
        job_id=job_id
    )

    return {"status": "processing_answers"}

# Shared memory checkpointer for the demo
memory = MemorySaver()



# ── Background Task ───────────────────────────────────────────────────────────

async def _run_extraction(job_id: str, request: ExtractionRequest):
    """Runs the full extraction pipeline in the background."""
    from runtime.main import get_adapter, get_llm_ingestion, get_llm_journalist, get_reader

    jobs = get_all_jobs()
    jobs[job_id]["status"] = "running"

    try:
        # Build the reader for this request
        reader = get_reader(request.reader_type, request.reader_config)
        jobs[job_id]["current_node"] = "loading_documents"

        # Load documents from Knowledge Hub + Master Cases
        documents = reader.load(request.expert_id)
        if not documents:
            raise ValueError(f"No documents found for expert: {request.expert_id}")

        logger.info(f"[Job:{job_id}] Loaded {len(documents)} documents")

        # Serialise documents for LangGraph state
        doc_dicts = [doc.to_dict() for doc in documents]

        # Build the extraction graph using the shared memory checkpointer
        adapter = get_adapter()
        # In this demo we pass the memory checkpointer to the graph builder, but here we just re-compile
        # Actually graph.py compiles its own memory checkpointer. For API resume to work with memory,
        # we need to share the graph instance.
        from core.graph import build_extraction_graph
        graph = build_extraction_graph(
            llm_ingestion=get_llm_ingestion(),
            llm_journalist=get_llm_journalist(),
            adapter=adapter,
        )
        # We override the checkpointer with our shared API one
        graph.checkpointer = memory

        # Create initial state
        initial_state = create_initial_state(
            expert_id=request.expert_id,
            domain=adapter.get_domain_id(),
            documents=doc_dicts,
            identity_override={
                "name": request.expert_name or "Unknown Expert",
                "role": request.expert_role or "Unknown Role",
            },
        )

        config = {"configurable": {"thread_id": job_id}}

        # Run the pipeline until interrupt
        jobs[job_id]["current_node"] = "ingestion"
        for event in graph.stream(initial_state, config=config):
            pass

        state = graph.get_state(config)
        
        if state.values.get("error"):
            raise ValueError(state.values["error"])

        if state.next:
            # We hit the interrupt
            jobs[job_id]["status"] = "awaiting_answers"
            jobs[job_id]["current_node"] = "awaiting_answers"
            jobs[job_id]["generated_questions"] = state.values.get("generated_questions", [])
            _save_jobs(jobs)
            logger.info(f"[Job:{job_id}] Pipeline paused. Awaiting answers.")
            return

        # It completed without interrupting (shouldn't happen unless error)
        jobs[job_id]["status"] = "complete"
        jobs[job_id]["final_manifest"] = state.values["final_manifest"]
        jobs[job_id]["final_prompt"] = state.values.get("final_prompt")
        
        _save_jobs(jobs)

    except Exception as e:
        logger.error(f"[Job:{job_id}] Extraction failed: {e}")
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = str(e)
        jobs[job_id]["current_node"] = None
        _save_jobs(jobs)

async def _resume_extraction(job_id: str):
    """Resumes the graph after expert answers are provided."""
    from runtime.main import get_adapter, get_llm_ingestion, get_llm_journalist

    jobs = get_all_jobs()
    answers = jobs[job_id].get("expert_answers", [])

    try:
        adapter = get_adapter()
        from core.graph import build_extraction_graph
        graph = build_extraction_graph(
            llm_ingestion=get_llm_ingestion(),
            llm_journalist=get_llm_journalist(),
            adapter=adapter,
        )
        graph.checkpointer = memory

        config = {"configurable": {"thread_id": job_id}}
        
        # Update the state with the answers
        graph.update_state(config, {"expert_answers": answers})

        jobs[job_id]["current_node"] = "answer_processor"
        _save_jobs(jobs)

        # Resume
        for event in graph.stream(None, config=config):
            pass

        state = graph.get_state(config)

        if state.values.get("error"):
            raise ValueError(state.values["error"])

        jobs[job_id]["status"] = "complete"
        jobs[job_id]["current_node"] = None
        jobs[job_id]["final_manifest"] = state.values.get("final_manifest")
        jobs[job_id]["final_prompt"] = state.values.get("final_prompt")
        jobs[job_id]["compilation_issues"] = state.values.get("compilation_issues", [])
        
        _save_jobs(jobs)
        logger.info(f"[Job:{job_id}] Extraction resumed and completed.")

    except Exception as e:
        logger.error(f"[Job:{job_id}] Resume failed: {e}")
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = str(e)
        jobs[job_id]["current_node"] = None
        _save_jobs(jobs)
