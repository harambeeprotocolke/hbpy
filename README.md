# harambee-sdk — Python SDK for Harambee Protocol

Official Python client library for the [Harambee Protocol](https://github.com/harambeeprotocolke).

## Install

```bash
pip install harambee-sdk
```

## Quick Start

```python
from harambee_sdk import HarambeeClient

client = HarambeeClient("https://node.harambee.net")

# Deploy a process with 3 mothers
deploy = client.deploy(
    mothers=["node1-addr", "node2-addr", "node3-addr"],
    children=3,
)
print(f"Process deployed: {deploy['txid']}")

# Submit a transaction (routed to the process's primary mother)
resp = client.submit(
    process=deploy["txid"],
    data="set greeting=Hello World",
    fee=1_000_000_000_000_000,  # 1 mHB
)
print(f"TX submitted: {resp['id']}")

# Wait for confirmation
confirmed = client.wait_committed(resp["id"], timeout=30)
if confirmed:
    print("✅ Transaction committed!")
```

## API Reference

### `HarambeeClient(base_url, verify_ssl=True, timeout=30)`

| Parameter | Type | Description |
|-----------|------|-------------|
| `base_url` | `str` | Node HTTPS address |
| `verify_ssl` | `bool` | Verify TLS certs (False for self-signed) |
| `timeout` | `int` | HTTP timeout in seconds |

`HarambeeClient` is a context manager and has `close()`.

### Client Methods

| Method | Returns | Description |
|--------|---------|-------------|
| `primary(process_id)` | `dict` | Resolve the process's primary mother route |
| `submit(process, data, fee=0, priority=0, ussd=False, children=0, request_id=None)` | `dict` | Submit a transaction (routes to the primary, follows one 421) |
| `submit_tx(msg, fee=0, request_id=None)` | `dict` | Post a pre-signed message to `POST /api/v1/tx` |
| `deploy(id=None, children=0, mothers=None, *, name="", mother_target=0, primary_mother="", module_format="", auto_scale=False, min_mothers=0, max_mothers=0, scale_up_threshold=0, scale_down_threshold=0, scale_cooldown_sec=0, scale_cost=0, fee_policy="")` | `dict` | Deploy a new process |
| `tx_status(msg_id, process_id=None, base_url=None)` | `dict` | Check tx status |
| `wait_committed(msg_id, timeout=30.0)` | `bool` | Poll until committed |
| `status()` | `dict` | Get node status |
| `state(process_id)` | `str` | Get state fingerprint |
| `read_key(process, key, wallet=None, read_pass=None, node_id=None)` | `dict` | Fetch a value with a Merkle proof and verify it locally |
| `registry()` | `dict` | Fetch the mesh-wide process registry |
| `mothers_who(process_id)` | `list` | List mothers |
| `add_mother(process_id, addr)` | `None` | Add mother dynamically |
| `remove_mother(process_id, addr)` | `None` | Remove mother dynamically |
| `mempool_pending(process_id)` | `list` | List pending txs |
| `burst_drain()` | `None` | Trigger immediate drain |
| `shutdown()` | `dict` | Graceful shutdown with mempool transfer |
| `peers()` | `dict` | Get peer list |
| `mem_stats()` | `dict` | Get memory stats |
| `close()` | `None` | Close the HTTP session |

### Verified reads

```python
res = client.read_key(
    "hb",
    "greeting",
    wallet="hb1...",       # optional: paying wallet (X-HB-Wallet)
    read_pass="...",       # optional: signed read pass (X-HB-ReadPass)
    node_id="...",         # optional: O(1) routing hint
)
if res["present"]:
    print(res["value"])    # bytes

print(client.registry())
```

`read_key` verifies the sparse-Merkle proof and binds the value to the proven
value before returning. An absent key is a valid non-inclusion proof
(`present: False`), not an error. `verify_proof(proof, root)` checks a proof without a client.

### Errors

| Exception | Attributes | When |
|-----------|------------|------|
| `NotPrimaryError` | `process`, `primary`, `primary_id`, `primary_url`, `self_id`, `self_url` | A node answered `421 Misdirected Request` |
| `ReadError` | `status`, `body`, `retry_after` | A read was rejected (402/429/503) |

### Retry helper

```python
from harambee_sdk import HarambeeClient, submit_with_retry

client = HarambeeClient("https://node.harambee.net")
resp = submit_with_retry(
    client,
    "hb",
    "set greeting=Hello",
    fee=1_000_000_000_000_000,
    timeout=30.0,
    poll_interval=0.5,
    max_retries=3,
)
print(resp["id"], resp["committed"])
```

`submit_with_retry(client, process, data, fee=0, timeout=30.0,
poll_interval=0.5, max_retries=3)` submits once and only polls for status — it
never submits a second time.

## Primary routing and safe retries

A process's writes are owned by exactly one node: its **primary mother**.
`submit()` resolves `GET /primary`, posts there with a generated `request_id`,
and returns after the node accepts the write. If the node answers `421
Misdirected Request`, the SDK follows `primary_id`/`primary_url` **once**,
resubmitting the same request id — it never fans out to several mothers, which
is what turns one logical submission into two executions.

Use `wait_committed` or `submit_with_retry` for confirmation. When retrying one
logical submission yourself, pass the same `request_id`.

## Context Manager

```python
with HarambeeClient("https://node.harambee.net") as client:
    status = client.status()
    print(f"Node ID: {status['id']}")
```

## Self-Signed Certs (Local Development)

```python
client = HarambeeClient("https://localhost:8080", verify_ssl=False)
```

## License

MIT
