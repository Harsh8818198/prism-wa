"""The worker is a separate process from the gateway: every tool a job needs must be set up in worker.main, or the job cannot reach Meta (found 28-Dec-2026: `social` and `calls` were set up only in the gateway)."""
import re
from pathlib import Path

from prism_wa import main, worker

WORKER = Path(worker.__file__).read_text(encoding="utf-8")
GATEWAY = Path(main.__file__).read_text(encoding="utf-8")

# modules that keep a Graph / vault / model that something must hand them, and that code run by the worker (jobs.run_once handlers, sweeps) reaches
NEEDED_BY_JOBS = ("ai_agent", "payments", "media", "capi", "template_pack", "calls", "social")


def test_the_worker_sets_up_every_tool_a_job_uses():
    body = WORKER[WORKER.index("def main()"):]
    for name in NEEDED_BY_JOBS:
        assert re.search(r"\b%s\.configure\(" % name, body), "worker.main never calls %s.configure" % name


def test_whatever_the_gateway_sets_up_for_jobs_the_worker_sets_up_too():
    gateway = set(re.findall(r"\b(\w+)\.configure\(", GATEWAY[GATEWAY.index("def create_app_from_env"):]))
    worker_side = set(re.findall(r"\b(\w+)\.configure\(", WORKER[WORKER.index("def main()"):]))
    gateway_only_by_design = {"ops_crm"}                                       # only the gateway connects a CRM; the sweep takes the vault as an argument
    missing = gateway - worker_side - gateway_only_by_design
    assert not missing, "set up in the gateway but not in the worker: %s" % sorted(missing)
