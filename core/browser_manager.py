"""Playwright browser lifecycle, channel/executable resolution, navigation, and diagnostics."""

from __future__ import annotations

import importlib.metadata
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.constants import BrowserStatus
from config.settings import get_settings
from services.logger import get_logger

logger = get_logger(__name__)

_SYSTEM_EDGE_PATHS: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)

# Cache whether default Playwright Chromium binary is blocked so "auto" doesn't stall repeatedly
_DEFAULT_BINARY_PERMITTED_CACHE: dict[str, bool] = {}


@dataclass
class BrowserDiagnostics:
    """Snapshot of Playwright and browser readiness."""

    status: BrowserStatus
    browser_engine: str
    headless: bool
    playwright_installed: bool
    is_connected: bool
    message: str
    executable_path: str | None = None
    browser_channel: str = "auto"
    playwright_version: str = ""


@dataclass
class NavigationResult:
    """Outcome of navigating a Playwright page to a target URL."""

    success: bool
    url: str
    status_code: int | None = None
    error_message: str = ""


class BrowserManager:
    """Manages Playwright initialization, authorized browser selection, navigation, and diagnostics."""

    def __init__(
        self,
        browser_engine: str | None = None,
        headless: bool | None = None,
        timeout_ms: int | None = None,
        browser_channel: str | None = None,
        executable_path: str | None = None,
    ) -> None:
        settings = get_settings()
        self.browser_engine = (browser_engine or settings.playwright_browser).lower()
        self.browser_channel = (
            settings.playwright_channel if browser_channel is None else browser_channel
        ).strip().lower() or "auto"
        self.executable_path = (
            settings.playwright_executable_path if executable_path is None else executable_path
        ).strip()
        self.headless = settings.playwright_headless if headless is None else headless
        self.timeout_ms = timeout_ms or settings.browser_timeout_ms
        self.screenshot_dir = settings.log_file.parent / "screenshots"

        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._active_channel_used: str = self.browser_channel

    @staticmethod
    def is_playwright_installed() -> bool:
        """Return True if the `playwright` Python package is importable."""
        try:
            import playwright.sync_api  # noqa: F401

            return True
        except ImportError:
            return False

    @staticmethod
    def get_playwright_version() -> str:
        """Return installed Playwright package version string, or empty if unavailable."""
        try:
            return importlib.metadata.version("playwright")
        except Exception:
            return ""

    @staticmethod
    def _probe_binary_permitted(binary_path: Path) -> tuple[bool, str]:
        """Verify whether an executable exists and can run `--version` without OS policy block."""
        if not binary_path.exists():
            return False, "missing"
        try:
            res = subprocess.run(
                [str(binary_path), "--version"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if res.returncode == 0:
                return True, res.stdout.strip() or "ok"
            return False, f"exit_code={res.returncode}"
        except OSError as exc:
            if getattr(exc, "winerror", None) == 4551:
                return False, "blocked_by_windows_app_control"
            return False, str(exc)
        except Exception as exc:
            return False, str(exc)

    def detect_environment_browsers(self) -> dict[str, Any]:
        """Inspect Playwright Chromium binary and authorized system Edge availability."""
        info: dict[str, Any] = {
            "playwright_installed": self.is_playwright_installed(),
            "playwright_version": self.get_playwright_version(),
            "default_chromium_path": "",
            "default_chromium_status": "unknown",
            "msedge_path": "",
            "msedge_status": "missing",
            "custom_executable_path": self.executable_path,
        }
        if not info["playwright_installed"]:
            return info

        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                launcher = getattr(pw, self.browser_engine, pw.chromium)
                default_path = Path(launcher.executable_path)
                info["default_chromium_path"] = str(default_path)
                ok, reason = self._probe_binary_permitted(default_path)
                info["default_chromium_status"] = "permitted" if ok else reason
        except Exception as exc:
            info["default_chromium_status"] = str(exc)

        for edge_path in _SYSTEM_EDGE_PATHS:
            if edge_path.exists():
                ok, reason = self._probe_binary_permitted(edge_path)
                info["msedge_path"] = str(edge_path)
                info["msedge_status"] = "permitted" if ok else reason
                break

        return info

    def _build_launch_candidates(self) -> list[tuple[str, dict[str, Any]]]:
        """Build ordered `(label, launch_kwargs)` attempts based on explicit configuration."""
        base_kwargs: dict[str, Any] = {"headless": self.headless}

        if self.executable_path:
            exe = Path(self.executable_path)
            if not exe.exists():
                raise FileNotFoundError(
                    f"Configured browser executable path does not exist: {self.executable_path}"
                )
            return [(f"custom:{exe.name}", {**base_kwargs, "executable_path": str(exe)})]

        if self.browser_engine != "chromium":
            return [(self.browser_engine, base_kwargs)]

        if self.browser_channel in {"msedge", "chrome"}:
            return [(self.browser_channel, {**base_kwargs, "channel": self.browser_channel})]

        if self.browser_channel == "default":
            return [("default", base_kwargs)]

        # "auto": prefer Playwright's bundled Chromium; if blocked by OS policy, use official Microsoft Edge if available
        return [
            ("default", base_kwargs),
            ("msedge", {**base_kwargs, "channel": "msedge"}),
        ]

    def _launch_browser(self, pw: Any) -> tuple[Any, str, str | None]:
        """Launch Playwright browser using configured channel/executable with clear diagnostics."""
        launcher = getattr(pw, self.browser_engine, pw.chromium)
        candidates = self._build_launch_candidates()
        errors: list[str] = []

        for label, kwargs in candidates:
            if label == "default" and self.browser_channel == "auto":
                default_exe = str(getattr(launcher, "executable_path", "") or "")
                if default_exe:
                    if default_exe not in _DEFAULT_BINARY_PERMITTED_CACHE:
                        ok, _ = self._probe_binary_permitted(Path(default_exe))
                        _DEFAULT_BINARY_PERMITTED_CACHE[default_exe] = ok
                    if not _DEFAULT_BINARY_PERMITTED_CACHE[default_exe]:
                        errors.append("[default] skipped (OS policy / binary unavailable)")
                        continue
            try:
                browser = launcher.launch(**kwargs)
                exec_path = kwargs.get("executable_path") or getattr(launcher, "executable_path", None)
                self._active_channel_used = label
                logger.info(
                    "Launched Playwright %s (channel=%s, headless=%s).",
                    self.browser_engine,
                    label,
                    self.headless,
                )
                return browser, label, str(exec_path) if exec_path else None
            except Exception as exc:
                err_msg = str(exc)
                errors.append(f"[{label}] {err_msg}")
                logger.warning("Playwright launch candidate '%s' failed: %s", label, err_msg)

        combined = " | ".join(errors)
        if "spawn UNKNOWN" in combined or "4551" in combined:
            raise RuntimeError(
                "Browser executable could not spawn (blocked by Windows Application Control or OS security policy). "
                f"Details: {combined}"
            )
        raise RuntimeError(f"Failed to launch Playwright browser: {combined}")

    def check_status(self, verify_launch: bool = False) -> BrowserDiagnostics:
        """Inspect Playwright availability and optionally test launching the browser."""
        pw_ver = self.get_playwright_version()
        if not self.is_playwright_installed():
            return BrowserDiagnostics(
                status=BrowserStatus.UNAVAILABLE,
                browser_engine=self.browser_engine,
                headless=self.headless,
                playwright_installed=False,
                is_connected=False,
                browser_channel=self.browser_channel,
                playwright_version=pw_ver,
                message="Playwright package is not installed. Run `pip install playwright`.",
            )

        if self._browser is not None and getattr(self._browser, "is_connected", lambda: False)():
            return BrowserDiagnostics(
                status=BrowserStatus.ACTIVE,
                browser_engine=self.browser_engine,
                headless=self.headless,
                playwright_installed=True,
                is_connected=True,
                browser_channel=self._active_channel_used,
                playwright_version=pw_ver,
                message=f"Active {self.browser_engine} ({self._active_channel_used}) browser session connected.",
            )

        if not verify_launch:
            env_info = self.detect_environment_browsers()
            default_status = env_info.get("default_chromium_status", "")
            edge_status = env_info.get("msedge_status", "")
            if default_status == "blocked_by_windows_app_control" and edge_status == "permitted":
                msg = (
                    f"Playwright v{pw_ver} installed. Bundled Chromium is blocked by Windows Application Control; "
                    "authorized Microsoft Edge channel is available."
                )
            elif default_status == "blocked_by_windows_app_control":
                msg = (
                    f"Playwright v{pw_ver} installed, but Chromium binary is blocked by Windows Application Control "
                    "(WinError 4551). Configure an authorized executable path or channel in Settings."
                )
            else:
                msg = (
                    f"Playwright v{pw_ver} installed ({self.browser_engine}, channel={self.browser_channel}). "
                    "Click 'Test Browser Connection' to verify browser launch."
                )
            return BrowserDiagnostics(
                status=BrowserStatus.READY,
                browser_engine=self.browser_engine,
                headless=self.headless,
                playwright_installed=True,
                is_connected=False,
                executable_path=env_info.get("msedge_path") or env_info.get("default_chromium_path") or None,
                browser_channel=self.browser_channel,
                playwright_version=pw_ver,
                message=msg,
            )

        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                browser, used_label, exec_path = self._launch_browser(pw)
                browser.close()

            return BrowserDiagnostics(
                status=BrowserStatus.READY,
                browser_engine=self.browser_engine,
                headless=self.headless,
                playwright_installed=True,
                is_connected=True,
                executable_path=exec_path,
                browser_channel=used_label,
                playwright_version=pw_ver,
                message=f"Playwright {self.browser_engine} ({used_label}) launched and verified successfully.",
            )
        except Exception as exc:
            logger.warning("Playwright launch check failed: %s", exc)
            return BrowserDiagnostics(
                status=BrowserStatus.ERROR,
                browser_engine=self.browser_engine,
                headless=self.headless,
                playwright_installed=True,
                is_connected=False,
                browser_channel=self.browser_channel,
                playwright_version=pw_ver,
                message=str(exc),
            )

    def start(self) -> Any:
        """Start a Playwright browser context for automation tasks."""
        if not self.is_playwright_installed():
            raise RuntimeError("Playwright is not installed.")
        if self._browser is not None and self._context is not None:
            return self._context

        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        try:
            self._browser, _, _ = self._launch_browser(self._playwright)
            self._context = self._browser.new_context(
                viewport={"width": 1280, "height": 900},
            )
            self._context.set_default_timeout(self.timeout_ms)
            return self._context
        except Exception:
            self.stop()
            raise

    def new_page(self) -> Any:
        """Open a new browser page within the active context."""
        if self._context is None:
            self.start()
        page = self._context.new_page()
        page.set_default_timeout(self.timeout_ms)
        return page

    def navigate_safely(
        self,
        page: Any,
        url: str,
        timeout_ms: int | None = None,
    ) -> NavigationResult:
        """Navigate to `url` with explicit load waits and structured error reporting."""
        effective_timeout = timeout_ms or self.timeout_ms
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=effective_timeout)
            try:
                page.wait_for_load_state("networkidle", timeout=min(effective_timeout, 8000))
            except Exception:
                # Google Forms may keep background connections open; DOM content is sufficient.
                pass

            status_code = response.status if response is not None else None
            final_url = page.url or url
            if status_code is not None and status_code >= 400:
                return NavigationResult(
                    success=False,
                    url=final_url,
                    status_code=status_code,
                    error_message=f"HTTP {status_code} returned while loading the form.",
                )

            return NavigationResult(
                success=True,
                url=final_url,
                status_code=status_code,
            )
        except Exception as exc:
            logger.warning("Navigation failed for %s: %s", url, exc)
            return NavigationResult(
                success=False,
                url=getattr(page, "url", url) or url,
                error_message=str(exc),
            )

    def capture_screenshot(
        self,
        page: Any,
        prefix: str = "diagnostic",
        output_dir: Path | None = None,
    ) -> Path | None:
        """Capture a full-page diagnostic screenshot and return its path."""
        if page is None:
            return None
        target_dir = Path(output_dir or self.screenshot_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        safe_prefix = "".join(c if c.isalnum() or c in {"-", "_"} else "_" for c in prefix)
        target_path = target_dir / f"{safe_prefix}_{timestamp}.png"
        try:
            page.screenshot(path=str(target_path), full_page=True)
            logger.info("Saved diagnostic screenshot to %s.", target_path)
            return target_path
        except Exception as exc:
            logger.warning("Failed to capture diagnostic screenshot: %s", exc)
            return None

    def stop(self) -> None:
        """Gracefully close browser context, browser, and Playwright."""
        try:
            if self._context is not None:
                try:
                    self._context.close()
                except Exception:
                    pass
            if self._browser is not None:
                try:
                    self._browser.close()
                except Exception:
                    pass
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
        finally:
            self._context = None
            self._browser = None
            self._playwright = None

    def __enter__(self) -> BrowserManager:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()
