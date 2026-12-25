"""Helm pre-delete hook. A failure must leave Redis and Postgres in place."""

import json
import os
import ssl
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def request(path, payload=None):
    context = ssl.create_default_context(cafile=str(SA / "ca.crt"))
    # Never send the projected token through an application proxy.
    client = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
    req = Request(
        "https://kubernetes.default.svc" + path,
        headers={
            "Authorization": "Bearer " + (SA / "token").read_text().strip(),
            "Content-Type": "application/merge-patch+json",
        },
        method="GET" if payload is None else "PATCH",
        data=None if payload is None else json.dumps(payload).encode(),
    )
    with client.open(req, timeout=15) as response:
        return json.load(response)


def drain(namespace, release, worker, selector):
    path = f"/apis/apps/v1/namespaces/{namespace}/deployments/{worker}"
    try:
        deployment = request(path)
    except HTTPError as error:
        if error.code != 404:
            raise
        # A partially installed release may never have created its Deployment.
    else:
        meta = deployment["metadata"]
        if meta.get("annotations", {}).get("meta.helm.sh/release-name") != release:
            raise RuntimeError("Refusing to scale a Deployment owned by another release")
        if deployment["spec"]["replicas"] != 0:
            request(path + "/scale", {
                "metadata": {"resourceVersion": meta["resourceVersion"]},
                "spec": {"replicas": 0},
            })
    # Deployment.status.replicas may already be zero while Pods are terminating.
    query = urlencode({"labelSelector": selector})
    while request(f"/api/v1/namespaces/{namespace}/pods?{query}")["items"]:
        print("Waiting for worker Pods to finish", flush=True)
        time.sleep(3)
    print("Worker Pods drained")


if __name__ == "__main__":
    drain((SA / "namespace").read_text().strip(), os.environ["RELEASE"],
          os.environ["WORKER"], os.environ["SELECTOR"])
