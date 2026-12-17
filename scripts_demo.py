"""Small runner for the deterministic baseline."""

import json

from app.api.server import build_demo_workflow

if __name__ == "__main__":
    workflow = build_demo_workflow()
    response = workflow.create_plan("soil_case_alluvial_loam")
    print(json.dumps(response.model_dump(mode="json"), ensure_ascii=False, indent=2))
