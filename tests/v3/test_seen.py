"""An explicit wait belongs to one action, evidence revision and authenticated viewer."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tempfile import TemporaryDirectory

from test_kernel import client, post

from macpd.api import bootstrap_workspace, start_service


def test_approval_and_seen_waits_survive_restart_without_waking_hosts():
    with TemporaryDirectory(dir="/tmp") as directory:
        workspace = bootstrap_workspace(directory)
        viewer = workspace.agents[0]
        prefix = f"/v3/action-holds/{workspace.human.endpoint_id}/"
        with (
            start_service(workspace) as service,
            closing(client(service, workspace.human)) as human,
            closing(client(service, workspace.agents[1])) as other,
        ):
            human.negotiate()
            other.negotiate()
            status, sent = human.call("POST", "/v3/messages", post(workspace))
            assert status == 201
            mid = sent["messageId"]
            condition = dict(
                messageId=mid, revision=1, viewerEndpointId=viewer.endpoint_id, condition="seen"
            )
            assert human.call("POST", prefix + "continue", condition)[1]["state"] == "pending"
            assert (
                human.call("POST", prefix + "approval", {**condition, "condition": "approval"})[1][
                    "state"
                ]
                == "pending"
            )
            assert human.call("POST", prefix + "old", {**condition, "revision": 2})[0] == 409
            assert (
                other.call(
                    "POST",
                    "/v3/seen-receipts",
                    dict(messageId=mid, revision=1, evidence="agent-turn-consumed"),
                )[0]
                == 200
            )
            assert human.call("GET", prefix + "continue")[1]["state"] == "pending"
            listing = f"/v3/action-holds?messageId={mid}"
            assert other.call("GET", listing) == (200, {"holds": []})

        with (
            start_service(workspace) as service,
            closing(client(service, workspace.human)) as human,
            closing(client(service, viewer)) as agent,
        ):
            human.negotiate()
            agent.negotiate()
            inbox = f"/v3/inbox?consumerId={viewer.consumer_id}"
            before = agent.call("GET", inbox)
            seen = dict(messageId=mid, revision=1, evidence="agent-turn-consumed")
            assert agent.call("POST", "/v3/seen-receipts", seen)[0] == 200
            assert agent.call("POST", "/v3/seen-receipts", seen)[0] == 200
            assert agent.call("GET", inbox) == before
            assert human.call("POST", prefix + "late", condition)[1]["state"] == "eligible"
            assert human.call("POST", prefix + "late/cancel", {})[1]["state"] == "cancelled"
            assert human.call("POST", prefix + "late/claim", {})[0] == 409
            assert human.call("GET", prefix + "approval")[1]["state"] == "pending"
            listed = {
                hold["actionId"]: hold["state"] for hold in agent.call("GET", listing)[1]["holds"]
            }
            assert listed == {"continue": "eligible", "approval": "pending", "late": "cancelled"}
            assert human.call("POST", prefix + "approval/approve", {})[0] == 403
            assert agent.call("POST", prefix + "approval/approve", {})[1]["state"] == "eligible"

            def claim(_):
                with closing(client(service, workspace.human)) as another:
                    another.negotiate()
                    return another.call("POST", prefix + "continue/claim", {})[0]

            with ThreadPoolExecutor(2) as pool:
                assert sorted(pool.map(claim, range(2))) == [200, 409]
            service.set_membership(viewer.endpoint_id, workspace.room_id, active=False)
            assert agent.call("GET", listing)[0] == 404
            assert human.call("GET", listing) == (200, {"holds": []})
