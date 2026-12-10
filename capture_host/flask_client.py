"""HTTP client for the Beerio Kart Pro capture API."""

import threading
import time

import requests


class CaptureClientError(Exception):
    """A capture API request failed."""


class FlaskClient:
    """Talks to the Flask app's /api/capture endpoints."""

    def __init__(self, base_url, token, timeout=15):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self):
        return {"X-Capture-Token": self.token}

    def list_sessions(self):
        """Return the sessions list (each: id, name, players, created_at)."""
        try:
            resp = requests.get(
                f"{self.base_url}/api/capture/sessions",
                headers=self._headers(), timeout=self.timeout)
        except requests.RequestException as exc:
            raise CaptureClientError(
                f"Could not reach the Flask app at {self.base_url}: {exc}"
            ) from exc
        self._check(resp)
        return resp.json().get("sessions", [])

    def get_track_templates(self):
        """The learned track-name templates: {slug: {name, png_b64}}.
        Empty on older servers that lack the endpoint."""
        try:
            resp = requests.get(
                f"{self.base_url}/api/capture/track-templates",
                headers=self._headers(), timeout=self.timeout)
        except requests.RequestException:
            return {}
        if resp.status_code != 200:
            return {}
        return resp.json().get("templates", {})

    def list_targets(self):
        """Tournaments whose Switches a watcher can follow: [{id, name,
        status, switches: [{switch, capture, target}]}]. Empty on older
        servers that lack the endpoint."""
        try:
            resp = requests.get(
                f"{self.base_url}/api/capture/targets",
                headers=self._headers(), timeout=self.timeout)
        except requests.RequestException:
            return []
        if resp.status_code != 200:
            return []
        return resp.json().get("tournaments", [])

    def post_capture(self, session_id, results, total_times=None,
                     lap_times=None, track_name=None, track_slug=None,
                     frame_jpeg=None, track_hint=None, needs_review=False):
        """Post a captured race. Returns the server JSON:
        {success, race_id, status, missing_players}."""
        payload = {"session_id": session_id, "results": results}
        if needs_review:
            # Derived results (e.g. finish order from lap timing) always
            # wait for review, even with auto-confirm on.
            payload["needs_review"] = True
        if total_times:
            payload["total_times"] = total_times
        if lap_times:
            payload["lap_times"] = lap_times
        if track_name:
            payload["track_name"] = track_name
        if track_slug:
            payload["track_slug"] = track_slug
        if frame_jpeg:
            payload["frame_jpeg"] = frame_jpeg
        if track_hint:
            payload["track_hint"] = track_hint
        try:
            resp = requests.post(
                f"{self.base_url}/api/capture/race",
                headers=self._headers(), json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise CaptureClientError(
                f"Could not reach the Flask app at {self.base_url}: {exc}"
            ) from exc
        self._check(resp)
        return resp.json()

    def post_heartbeat(self, session_id):
        """One presence beat. Best effort: an unreachable app or an
        older server without the endpoint is silently ignored."""
        try:
            requests.post(
                f"{self.base_url}/api/capture/heartbeat",
                headers=self._headers(), json={"session_id": session_id},
                timeout=5)
        except requests.RequestException:
            pass

    def follow_heartbeat(self, tournament_id, switch, session_id=None):
        """A presence beat from a watcher following a Switch. Returns
        the app's reply {status, target}, where target is the heat that
        Switch should be capturing (or None); {"gone": True} when the
        tournament no longer exists; None when the app could not be
        reached or did not understand, so the caller keeps what it has."""
        try:
            resp = requests.post(
                f"{self.base_url}/api/capture/heartbeat",
                headers=self._headers(),
                json={"tournament_id": tournament_id, "switch": switch,
                      "session_id": session_id},
                timeout=5)
        except requests.RequestException:
            return None
        if resp.status_code == 404:
            return {"gone": True}
        if resp.status_code != 200:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def start_heartbeat(self, session_id, interval=5):
        """Beat every `interval` seconds from a daemon thread, so the
        app can show a 'capture live' badge while the watcher runs.
        The thread dies with the process; there is nothing to stop."""
        def loop():
            while True:
                self.post_heartbeat(session_id)
                time.sleep(interval)
        thread = threading.Thread(target=loop, daemon=True,
                                  name="capture-heartbeat")
        thread.start()
        return thread

    @staticmethod
    def _check(resp):
        if resp.status_code >= 400:
            try:
                message = resp.json().get("error", resp.text)
            except ValueError:
                message = resp.text
            raise CaptureClientError(f"HTTP {resp.status_code}: {message}")
