"""Seed a stopped model stage in the isolated browser-test database."""

import json
import sys
from pathlib import Path

from sqlalchemy.orm import Session

from agents_ide.config import Settings
from agents_ide.domain.common import new_id, to_json, utc_now
from agents_ide.engine.run_configuration import effective_snapshot
from agents_ide.persistence.database import create_database
from agents_ide.persistence.models import HarnessProfile, Run, StepExecution
from agents_ide.security.native_credentials import fingerprint
from agents_ide.services.transactions import begin_write

data_dir, run_id = sys.argv[1:3]
engine = create_database(Settings(data_dir=Path(data_dir)))
with Session(engine) as session:
    begin_write(session)
    run = session.get(Run, run_id)
    execution = StepExecution(
        id=new_id(),
        run_id=run_id,
        node_id="agenttask_3",
        visit_index=1,
        cycle_id=0,
        status="waiting_input",
    )
    session.add(execution)
    session.flush()
    run.current_node_id, run.current_execution_id = "agenttask_3", execution.id
    run.state, run.state_version = "waiting_input", run.state_version + 1
    run.waiting_reason_json = to_json(
        {
            "code": "configuration_invalid",
            "details": {
                "node_id": "agenttask_3",
                "error": "configuration_invalid",
                "reason": "configuration_invalid",
            },
            "allowed_actions": ["resolve", "resume", "stop", "cancel"],
        }
    )
    runtime = json.loads(run.runtime_json)
    runtime.update(next_node_id="agenttask_3", cycle_id=0)
    if "--native" in sys.argv:
        # No worker runs in this fixture. A real native file and a seeded fresh
        # catalog exercise repinning without invoking a live Codex account.
        dependencies = effective_snapshot(run)["dependencies"]
        ref = dependencies["nodes"]["agenttask_3"]["candidates"][0]["harness_profile_id"]
        profile = session.get(HarnessProfile, ref)
        profile.executable_path = sys.executable
        profile.catalog_fingerprint = fingerprint("codex", sys.executable)
        profile.catalog_models_json = to_json(["old-model"])
        profile.catalog_metadata_json = to_json({"old-model": {"source": "native_catalog"}})
        profile.catalog_fetched_at = utc_now()
        dependencies["harness_profiles"][ref]["executable_path"] = str(
            Path(data_dir) / "removed-codex.exe"
        )
        runtime["template_configuration"] = {
            "execution_mode": "real", "dependencies": dependencies
        }
    run.runtime_json = to_json(runtime)
    run.resume_target_json = to_json(
        {
            "action": "retry_attempt",
            "node_id": "agenttask_3",
            "execution_id": execution.id,
            "blockers": ["configuration_invalid"],
        }
    )
    session.commit()
engine.dispose()
