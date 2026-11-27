# Jobs HTTP

`GET /sessions/{session_id}/threads/{thread_id}/jobs` lists live jobs.
Use `POST .../jobs/{job_id}/stop` or `POST .../jobs/stop` for cancellation.
Live updates come from the job owner. History and output use the Jobs API
and `/jobs history`. See [Jobs](jobs.md).
