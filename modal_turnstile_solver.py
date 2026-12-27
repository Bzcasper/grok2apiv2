"""Turnstile solver on Modal — wraps grok2apiv2's scripts/turnstile_solver/api_solver.py.

Usage:
  modal deploy modal_turnstile_solver.py   # -> https://<workspace>--turnstile-solver-web.modal.run
  curl 'https://<url>/turnstile?url=<page>&sitekey=<key>'   # -> {"errorId":0,"taskId":"..."}
  curl 'https://<url>/result?id=<taskId>'                   # -> {"status":"processing"} | {"errorId":0,"status":"ready","solution":{"token":"..."}}

Point grok2apiv2 at it: register.solver_url / TURNSTILE_SOLVER_URL=<modal url>
(max_containers=1 is required: solve results live in process memory.)
"""
import modal

app = modal.App("turnstile-solver")

image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("quart", "playwright", "rich")
    .run_commands("playwright install --with-deps chromium")
    .add_local_dir("scripts/turnstile_solver", "/opt/solver")
)


@app.function(
    image=image,
    timeout=600,
    memory=4096,
    min_containers=1,
    max_containers=1,
)
@modal.asgi_app()
def web():
    import sys

    sys.path.insert(0, "/opt/solver")
    from api_solver import create_app  # noqa: E402

    return create_app(
        headless=True,
        useragent=None,
        debug=False,
        browser_type="chromium",
        thread=2,
        proxy_support=False,
        use_random_config=True,
        browser_name=None,
        browser_version=None,
    )
