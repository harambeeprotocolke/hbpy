"""
harambee-sdk — Official Python SDK for the Harambee Protocol

Usage:
    from harambee_sdk import HarambeeClient

    client = HarambeeClient("https://node.harambee.net")

    # Submit a transaction
    resp = client.submit(process="my-process-id", data="set greeting=Hello", fee=1_000_000_000_000_000)

    # Wait for confirmation
    confirmed = client.wait_committed(resp["id"], timeout=30)

    # Deploy a new process
    deploy = client.deploy(children=3, mothers=["node1-addr", "node2-addr"])
"""

import base64
import hashlib
import time
import uuid
from urllib.parse import quote

import requests
from typing import Optional, List, Dict, Any


# ── Sparse-Merkle-tree proof verification ───────────────────────────────
#
# Proof-carrying reads answer with the value AND a witness that it belongs to
# the state root. Verifying locally means the serving node cannot lie about a
# value and a rolled-back read is detectable. This is the architecture's
# trustless read path (GET /api/v1/key).


def _h256_bytes(v: Any) -> bytes:
    if isinstance(v, (bytes, bytearray)):
        return bytes(v)
    if isinstance(v, str):
        return bytes.fromhex(v[2:] if v.startswith("0x") else v)
    if isinstance(v, (list, tuple)):
        return bytes(int(x) for x in v)
    raise ValueError("hbpy: expected a 32-byte hash")


def _b64(s: Any) -> bytes:
    if not s:
        return b""
    return base64.b64decode(s)


def _sha(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _bit(h: bytes, d: int) -> int:
    return (h[d >> 3] >> (7 - (d & 7))) & 1


def _leaf_digest(key_hash: bytes, value_hash: bytes) -> bytes:
    return _sha(b"\x00" + key_hash + value_hash)


def _branch_digest(left: bytes, right: bytes) -> bytes:
    return _sha(b"\x01" + left + right)


def verify_proof(proof: Dict[str, Any], root: Any) -> bool:
    """Verify a read proof against a state root.

    Leaf = sha256(0x00 || keyHash || valueHash); branch = sha256(0x01 || left
    || right); an empty child is 32 zero bytes. Needs no state and no trust in
    the serving node.
    """
    if not proof:
        return False
    root_b = _h256_bytes(root)
    kh = _sha(_b64(proof.get("Key")))
    if proof.get("Present"):
        h = _leaf_digest(kh, _sha(_b64(proof.get("Value"))))
    elif proof.get("OccupantPath") is not None:
        if proof.get("OccupantValue") is None:
            return False
        op = _h256_bytes(proof["OccupantPath"])
        if op == kh:
            return False
        h = _leaf_digest(op, _h256_bytes(proof["OccupantValue"]))
    else:
        h = b"\x00" * 32
    siblings = proof.get("Siblings") or []
    for i, sib in enumerate(siblings):
        depth = int(proof.get("LeafDepth", 0)) - 1 - i
        if depth < 0:
            return False
        s = _h256_bytes(sib)
        h = _branch_digest(h, s) if _bit(kh, depth) == 0 else _branch_digest(s, h)
    return h == root_b


class ReadError(Exception):
    """A non-200 read response (402 budget, 429 rate limit, 503 not a replica)."""

    def __init__(self, status: int, body: str, retry_after: Optional[float] = None):
        self.status = status
        self.body = body
        self.retry_after = retry_after
        super().__init__(f"read rejected: {status} {body}")


class NotPrimaryError(Exception):
    """The write reached a node that is not the process's primary mother.

    The node did NOT sign or admit it. Resubmit to ``primary_url`` with the
    same ``request_id``; ``primary_id`` is the primary's stable nodeID.
    """

    def __init__(self, process, primary, primary_id, primary_url, self_id, self_url):
        self.process = process
        self.primary = primary
        self.primary_id = primary_id
        self.primary_url = primary_url
        self.self_id = self_id
        self.self_url = self_url
        super().__init__(
            f"not the primary mother for process {process!r}: "
            f"primary is {primary_id or primary} ({primary_url}); resubmit there"
        )


class HarambeeClient:
    """Client for interacting with Harambee nodes over HTTPS."""

    def __init__(self, base_url: str, verify_ssl: bool = True, timeout: int = 30):
        """
        Create a new Harambee client.

        Args:
            base_url: Node HTTPS address (e.g., "https://node.harambee.net")
            verify_ssl: Whether to verify TLS certs. Set False for self-signed certs.
            timeout: HTTP request timeout in seconds.
        """
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.verify = verify_ssl
        self.session.headers["Content-Type"] = "application/json"
        self.timeout = timeout
        # process -> (primary info dict, monotonic timestamp)
        self._primary_cache: Dict[str, tuple] = {}

    def close(self):
        """Close the underlying HTTP session."""
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ── Transaction Submission ──────────────────────────────────────────

    def submit(
        self,
        process: str,
        data: str,
        fee: int = 0,
        priority: int = 0,
        ussd: bool = False,
        children: int = 0,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Submit a transaction to the process's primary mother.

        The client pre-resolves ``GET /primary`` and posts there. If the node
        answers 421 (moved or stale cache), the write is resubmitted ONCE to
        the primary URL with the same ``request_id`` — never fanned out to
        several mothers, which is what turns one logical submission into two
        executable messages.

        Args:
            process: Target process ID
            data: Message data (e.g., "set key=value")
            fee: Transaction fee in mHB
            priority: Transaction priority (0-255)
            ussd: Whether this is a USSD transaction
            children: Raises the verification dial above the process floor
            request_id: Idempotency key; generated when omitted. Reuse it when
                retrying one logical submission.

        Returns:
            Dict with "id" key containing the message ID
        """
        if not request_id:
            request_id = uuid.uuid4().hex
        body = {
            "process": process,
            "data": data,
            "fee": fee,
            "priority": priority,
            "ussd": ussd,
            "children": children,
            "request_id": request_id,
        }
        base = self.base_url
        try:
            info = self.primary(process)
            if info and not info.get("isSelf") and info.get("primary_url"):
                base = info["primary_url"]
        except Exception:
            # Old node without /primary: try the base URL; its 421 (if any)
            # carries the routing answer.
            pass
        try:
            return self._submit_at(base, body)
        except NotPrimaryError as np:
            if np.primary_url and np.primary_url.rstrip("/") != base.rstrip("/"):
                self._primary_cache[process] = (
                    {
                        "primary": np.primary,
                        "primary_id": np.primary_id,
                        "primary_url": np.primary_url,
                        "isSelf": False,
                    },
                    time.monotonic(),
                )
                return self._submit_at(np.primary_url, body)
            raise

    def _submit_at(self, base: str, body: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._normalize_submit(self._post_json(
                "/api/v1/submit?async=1", body, base_url=base))
        except requests.HTTPError as exc:
            resp = exc.response
            if resp is not None and resp.status_code == 421:
                try:
                    data = resp.json()
                except Exception:
                    data = {}
                if data.get("error") == "not_primary":
                    raise NotPrimaryError(
                        data.get("process", body.get("process", "")),
                        data.get("primary", ""),
                        data.get("primary_id", ""),
                        data.get("primary_url", ""),
                        data.get("self", ""),
                        data.get("self_url", ""),
                    ) from None
            raise

    @staticmethod
    def _normalize_submit(resp: Any) -> Any:
        if isinstance(resp, dict):
            if resp.get("msg_id"):
                resp["id"] = resp["msg_id"]
            elif isinstance(resp.get("id"), list):
                resp["id"] = bytes(resp["id"]).hex()
        return resp

    def primary(self, process_id: str) -> Dict[str, Any]:
        """Resolve the process's primary mother (cached for 30 seconds)."""
        cached = self._primary_cache.get(process_id)
        if cached and time.monotonic() - cached[1] < 30:
            return cached[0]
        info = self._get_json(f"/primary?process={process_id}")
        self._primary_cache[process_id] = (info, time.monotonic())
        return info

    # ── Process Deployment ──────────────────────────────────────────────

    def deploy(
        self,
        id: Optional[str] = None,
        children: int = 0,
        mothers: Optional[List[str]] = None,
        *,
        name: str = "",
        mother_target: int = 0,
        primary_mother: str = "",
        module_format: str = "",
        auto_scale: bool = False,
        min_mothers: int = 0,
        max_mothers: int = 0,
        scale_up_threshold: int = 0,
        scale_down_threshold: int = 0,
        scale_cooldown_sec: int = 0,
        scale_cost: int = 0,
        fee_policy: str = "",
    ) -> Dict[str, Any]:
        """
        Deploy a new process on the node.

        Args:
            id: Process ID (auto-generated if None)
            children: Number of child processes
            mothers: List of mother node addresses (auto-selected if None)

        Returns:
            Dict with "txid" and "fee" keys
        """
        return self._post_json(
            "/api/v1/deploy",
            {
                "id": id or "",
                "name": name,
                "children": children,
                "mother_target": mother_target,
                "mothers": mothers or [],
                "primary_mother": primary_mother,
                "module_format": module_format,
                "auto_scale": auto_scale,
                "min_mothers": min_mothers,
                "max_mothers": max_mothers,
                "scale_up_threshold": scale_up_threshold,
                "scale_down_threshold": scale_down_threshold,
                "scale_cooldown_sec": scale_cooldown_sec,
                "scale_cost": scale_cost,
                "fee_policy": fee_policy,
            },
        )

    def submit_tx(
        self,
        msg: Dict[str, Any],
        fee: int = 0,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Post a pre-signed message to the trustless write endpoint.

        ``msg`` is the caller-signed types.Message envelope; the node verifies
        the signature and admits it. Use this when the caller holds the key,
        instead of the node-signed :meth:`submit`.
        """
        body: Dict[str, Any] = {"msg": msg, "fee": fee}
        if request_id:
            body["request_id"] = request_id
        return self._post_json("/api/v1/tx", body)

    # ── Transaction Status ──────────────────────────────────────────────

    def tx_status(self, msg_id: str, process_id: Optional[str] = None,
                  base_url: Optional[str] = None) -> Dict[str, Any]:
        """
        Check if a transaction has been committed.

        Args:
            msg_id: Transaction message ID (hex)
            process_id: Optional process ID
            base_url: Optional node to query (defaults to this client's node)

        Returns:
            Dict with "msg_id", "status", "committed" keys
        """
        url = f"/tx/status?id={msg_id}"
        if process_id:
            url += f"&process={process_id}"
        return self._get_json(url, base_url=base_url)

    def wait_committed(self, msg_id: str, timeout: float = 30.0) -> bool:
        """
        Poll until a transaction is committed or timeout expires.

        Args:
            msg_id: Transaction message ID
            timeout: Maximum wait time in seconds

        Returns:
            True if committed, False if timed out
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                status = self.tx_status(msg_id)
                if status.get("committed"):
                    return True
            except Exception:
                pass
            time.sleep(0.2)
        return False

    # ── Node Status ─────────────────────────────────────────────────────

    def status(self) -> Dict[str, Any]:
        """Fetch the node's live status."""
        return self._get_json("/api/v1/status")

    def state(self, process_id: str) -> str:
        """
        Fetch a process's state fingerprint.

        This endpoint is LOCAL by design: it reports the state this node
        replicates and a non-mother answers 503. For a read that works on any
        node and is verified client-side, use :meth:`read_key`.

        Returns:
            The canonical state fingerprint string
        """
        res = self._get_json(f"/api/v1/state/{process_id}")
        return res.get("fingerprint", "")

    def read_key(
        self,
        process: str,
        key: str,
        wallet: Optional[str] = None,
        read_pass: Optional[str] = None,
        node_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch one state value with its Merkle proof and verify it locally.

        Works on any node: a non-mother forwards the read one hop to the
        process's primary mother. The proof is checked against the root the
        response claims, and the returned value is bound to the proven value,
        so the server cannot lie about it.

        Args:
            process: Process ID
            key: State key
            wallet: Paying wallet header (paid read tier)
            read_pass: Signed read pass header (bypasses the anonymous quota)
            node_id: O(1) routing hint (responding node id from a prior read)

        Returns:
            Dict with ``key``, ``value`` (bytes), ``present``, ``root`` (hex),
            ``height``, ``node_id`` and ``slot``.

        Raises:
            ReadError: on a 402/429/503 read response
            ValueError: when the proof does not verify
        """
        path = f"/api/v1/key?process={quote(process)}&key={quote(key)}"
        if node_id:
            path += f"&nodeID={quote(node_id)}"
        headers = self._read_headers(wallet, read_pass)
        resp = self.session.get(self.base_url + path, headers=headers, timeout=self.timeout)
        if resp.status_code != 200:
            retry_after = None
            ra = resp.headers.get("Retry-After")
            if ra:
                try:
                    retry_after = float(ra)
                except ValueError:
                    retry_after = None
            raise ReadError(resp.status_code, resp.text, retry_after)
        out = resp.json()
        proof = out.get("proof") or {}
        root = _h256_bytes(out.get("root"))
        if _b64(proof.get("Key")) != key.encode():
            raise ValueError("read: proof is for a different key")
        if _h256_bytes(proof.get("Root")) != root or not verify_proof(proof, root):
            raise ValueError("read: proof failed verification")
        value = _b64(out.get("value"))
        if proof.get("Present"):
            if value != _b64(proof.get("Value")):
                raise ValueError("read: value does not match the proof")
        elif value:
            raise ValueError("read: non-inclusion proof carried a value")
        return {
            "key": out.get("key", key),
            "value": value,
            "present": bool(proof.get("Present")),
            "root": root.hex(),
            "height": out.get("height", 0),
            "node_id": out.get("nodeId"),
            "slot": out.get("slot"),
        }

    @staticmethod
    def _read_headers(wallet: Optional[str], read_pass: Optional[str]) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if wallet:
            headers["X-HB-Wallet"] = wallet
        if read_pass:
            headers["X-HB-ReadPass"] = read_pass
        return headers

    def registry(self) -> Dict[str, Any]:
        """Fetch the mesh-wide process registry (config + mother sets).

        Every node can serve it, including for processes it does not replicate.
        """
        return self._get_json("/registry")

    # ── Mother Management ───────────────────────────────────────────────

    def mothers_who(self, process_id: str) -> List[Dict[str, Any]]:
        """List all mothers for a process (accepts the {process, mothers} wrapper)."""
        data = self._get_json(f"/mothers/who?process={process_id}")
        if isinstance(data, dict) and "mothers" in data:
            return data["mothers"]
        return data

    def add_mother(self, process_id: str, mother_addr: str) -> None:
        """Dynamically add a mother to a running process."""
        self._post_json(
            "/api/v1/add-mother",
            {"process": process_id, "mother": mother_addr},
        )

    def remove_mother(self, process_id: str, mother_addr: str) -> None:
        """Dynamically remove a mother from a running process."""
        self._post_json(
            "/api/v1/remove-mother",
            {"process": process_id, "mother": mother_addr},
        )

    # ── Mempool ─────────────────────────────────────────────────────────

    def mempool_pending(self, process_id: str) -> List[Dict[str, Any]]:
        """Get all pending transactions for a process."""
        return self._get_json(f"/mempool/pending?process={process_id}")

    def burst_drain(self) -> None:
        """Trigger an immediate drain of all pending transactions."""
        self._post_json("/api/v1/burst-drain", {})

    # ── Graceful Shutdown ───────────────────────────────────────────────

    def shutdown(self) -> Dict[str, str]:
        """
        Trigger a graceful shutdown. Mempool is transferred to secondaries.

        Returns:
            Dict with "status" and "message" keys
        """
        return self._post_json("/shutdown", None)

    # ── Peers ───────────────────────────────────────────────────────────

    def peers(self) -> Dict[str, Any]:
        """Get the node's peer list."""
        return self._get_json("/peers")

    # ── Memory Stats ────────────────────────────────────────────────────

    def mem_stats(self) -> Dict[str, Any]:
        """Get the node's memory stats (Go heap + RSS)."""
        return self._get_json("/api/v1/mem")

    # ── HTTP Helpers ────────────────────────────────────────────────────

    def _post_json(self, path: str, body: Any, base_url: Optional[str] = None) -> Any:
        url = (base_url or self.base_url).rstrip("/") + path
        resp = self.session.post(url, json=body, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def _get_json(self, path: str, base_url: Optional[str] = None) -> Any:
        url = (base_url or self.base_url).rstrip("/") + path
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()



def submit_with_retry(
    client: HarambeeClient,
    process: str,
    data: str,
    fee: int = 0,
    timeout: float = 30.0,
    poll_interval: float = 0.5,
    max_retries: int = 3,
) -> dict:
    """
    Submit and wait for confirmation without ever fanning out.

    ``client.submit`` already resolves the primary, follows one 421, and
    reuses one request_id. This helper only polls /tx/status (on the primary,
    then the client's own node) — it never submits a second time. A duplicate
    submission is exactly how one logical request becomes two executions.

    Returns:
        Dict with 'id' and 'committed' keys
    """
    resp = client.submit(process=process, data=data, fee=fee)
    msg_id = resp["id"]

    base = client.base_url
    try:
        info = client.primary(process)
        if info and not info.get("isSelf") and info.get("primary_url"):
            base = info["primary_url"]
    except Exception:
        pass

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if client.tx_status(msg_id, process, base_url=base).get("committed"):
                return {"id": msg_id, "committed": True}
        except Exception:
            pass
        if base.rstrip("/") != client.base_url.rstrip("/"):
            try:
                if client.tx_status(msg_id, process).get("committed"):
                    return {"id": msg_id, "committed": True}
            except Exception:
                pass
        time.sleep(poll_interval)

    return {"id": msg_id, "committed": False}
