"""Throwaway Modal proof that Camoufox launches and has outbound egress.

Run: ``modal run modal_camoufox_spike.py``. A successful run prints a JSON
record containing the page title and final URL.
"""
import modal

app = modal.App("grok2api-camoufox-spike")
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install(
        "ca-certificates", "dbus-x11", "libasound2", "libatk-bridge2.0-0",
        "libatk1.0-0", "libdbus-1-3", "libdbus-glib-1-2", "libdrm2",
        "libgbm1", "libgtk-3-0", "libnss3", "libx11-xcb1", "libxcomposite1",
        "libxdamage1", "libxfixes3", "libxrandr2", "libxshmfence1", "unzip", "wget", "xvfb",
    )
    .pip_install("camoufox==0.4.11", "playwright==1.51.0")
    .run_commands(
        "python -m camoufox fetch",
        "wget -q https://github.com/daijro/camoufox/releases/download/v135.0.1-beta.24/camoufox-135.0.1-beta.24-lin.x86_64.zip -O /tmp/camoufox.zip"
        " && mkdir -p /opt/camoufox-135 && unzip -q /tmp/camoufox.zip -d /opt/camoufox-135"
        " && rm /tmp/camoufox.zip",
    )
)


@app.function(image=image, timeout=300)
async def prove_camoufox() -> dict[str, str]:
    from camoufox.async_api import AsyncCamoufox

    async with AsyncCamoufox(
        headless="virtual",
        executable_path="/opt/camoufox-135/camoufox-bin",
        firefox_user_prefs={
            "security.sandbox.content.level": 0,
            "security.sandbox.rdd.level": 0,
            "security.sandbox.gpu.level": 0,
        },
        env={
            "MOZ_DISABLE_CONTENT_SANDBOX": "1",
            "MOZ_DISABLE_GMP_SANDBOX": "1",
            "MOZ_DISABLE_RDD_SANDBOX": "1",
        },
    ) as browser:
        page = await browser.new_page()
        await page.goto("https://accounts.x.ai", wait_until="domcontentloaded", timeout=60_000)
        return {"browser": "camoufox", "url": page.url, "title": await page.title()}


@app.local_entrypoint()
def main() -> None:
    print(prove_camoufox.remote())
