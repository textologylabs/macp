"""AC16 replay and pacing against the real socket. Set MACP_RUN_RELEASE_LOAD=1 for A3."""

import http.client
import os
import platform
import sqlite3
import statistics
import sys
import time
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory

from macpd.api import DropResponse, bootstrap_workspace, start_service

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "v3"))
from test_kernel import client, post  # noqa: E402


def test_ordered_delivery_after_faults_and_restart():
    full = os.environ.get("MACP_RUN_RELEASE_LOAD") == "1"
    paced, total = (6000, 10000) if full else (0, 36)
    unique = set()
    timings = []
    fault_at = [None]

    def inject(phase):
        if phase == fault_at[0]:
            fault_at[0] = None
            if phase == "after_commit":
                raise DropResponse
            raise sqlite3.OperationalError("database or disk is full")

    with TemporaryDirectory(dir="/tmp") as root:
        workspace = bootstrap_workspace(root)
        recipient = workspace.agents[0]
        for start, end in ((0, total // 2), (total // 2, total)):
            with ExitStack() as stack:
                service = stack.enter_context(start_service(workspace, fault=inject))

                def open_human():
                    value = stack.enter_context(closing(client(service, workspace.human)))
                    value.negotiate()
                    return value

                human = open_human()
                agent = stack.enter_context(closing(client(service, recipient)))
                agent.negotiate()
                began = time.monotonic()
                for i in range(start, end):
                    if i < paced:
                        time.sleep(max(0, began + (i - start) / 10 - time.monotonic()))
                    payload = post(workspace, key=f"release-{i}", expectedVersion=1)
                    if i == 7:
                        fault_at[0] = "after_commit"
                        try:
                            human.call("POST", "/v3/messages", payload)
                        except http.client.RemoteDisconnected:
                            pass
                        else:
                            raise AssertionError("Expected a dropped response")
                        human = open_human()
                    if i == 9:
                        fault_at[0] = "before_commit"
                        assert human.call("POST", "/v3/messages", payload)[0] == 503
                        human = open_human()
                    status, receipt = human.call("POST", "/v3/messages", payload)
                    assert status == (200 if i == 7 else 201), (i, receipt)
                    accepted = time.perf_counter()
                    assert receipt["topicPosition"] == i + 1
                    assert receipt["messageId"] not in unique
                    unique.add(receipt["messageId"])
                    code, page = agent.call(
                        "GET", f"/v3/inbox?consumerId={recipient.consumer_id}&limit=1"
                    )
                    assert code == 200 and len(page["entries"]) == 1
                    assert page["entries"][0]["message"]["messageId"] == receipt["messageId"]
                    code, acknowledgement = agent.call(
                        "POST",
                        "/v3/inbox/receipts",
                        dict(consumerId=recipient.consumer_id, through=page["nextAfter"]),
                    )
                    assert code == 200 and acknowledgement["confirmedThrough"] == i + 1
                    if i < paced or not full:
                        timings.append((time.perf_counter() - accepted) * 1000)
        assert len(unique) == total
        p95 = statistics.quantiles(timings, n=100)[94]
        print(
            f"unique={total} paced={paced} adapter-receipt-p95-ms={p95:.2f} arch={platform.machine()} macOS={platform.mac_ver()[0]}"
        )
        assert p95 < 1000
