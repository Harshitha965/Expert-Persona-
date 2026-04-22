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
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel

from core.graph import build_extraction_graph, create_initial_state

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
        "compilation_issues": [],
    }

    _save_jobs(_jobs)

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
        "compilation_issues": job.get("compilation_issues", []),
        "shadow_approved": False,
    }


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

        # Build the extraction graph
        adapter = get_adapter()
        graph = build_extraction_graph(
            llm_ingestion=get_llm_ingestion(),
            llm_journalist=get_llm_journalist(),
            adapter=adapter,
        )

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

        # Run the pipeline
        _jobs[job_id]["current_node"] = "ingestion"
        final_state = graph.invoke(initial_state)

        if final_state.get("error"):
            raise ValueError(final_state["error"])

        jobs[job_id]["status"] = "complete"
        jobs[job_id]["current_node"] = None
        jobs[job_id]["final_manifest"] = final_state["final_manifest"]
        jobs[job_id]["compilation_issues"] = final_state.get("compilation_issues", [])
        
        _save_jobs(jobs)

        logger.info(f"[Job:{job_id}] Extraction complete for expert: {request.expert_id}")

    except Exception as e:
        logger.error(f"[Job:{job_id}] Extraction failed: {e}")
        _jobs[job_id]["status"] = "failed"
        _jobs[job_id]["error"] = str(e)
        _jobs[job_id]["current_node"] = None
        _save_jobs(_jobs)
