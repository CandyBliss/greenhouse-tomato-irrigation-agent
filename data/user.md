# Demo greenhouse administrator

- User ID: `operator-demo`
- Role: greenhouse operator
- Managed test cases: `soil_case_alluvial_loam`, `soil_case_loam`, `soil_case_red_loam`, `substrate_case_cocopeat` (location unknown; parameters are experimental settings)
- Confirmation channel: Web console / local API confirmation endpoint
- Permission: propose plans, confirm simulated irrigation, pause system
- Restricted action: resume automatic mode requires an explicit operator request; the Agent cannot resume it
- Notes: this file stores identity and preferences only. Site facts belong in `data/test_cases/*.json`; recent sensor facts belong in `recent_state`.
