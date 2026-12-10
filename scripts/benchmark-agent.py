#!/usr/bin/env python3
import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen


sys.path.insert(0, str(Path(__file__).parents[1] / "runtime" / "api"))
from agent_router import router_payload  # noqa: E402


def post(url, payload, stream=False):
    request = Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    started = time.perf_counter()
    with urlopen(request, timeout=120) as response:
        if not stream:
            return json.loads(response.read()), started
        first_token = None
        result = None
        for line in response:
            if not line.startswith(b"data: "):
                continue
            data = line[6:].strip()
            if data == b"[DONE]":
                break
            event = json.loads(data)
            result = event
            choices = event.get("choices", [])
            content = choices[0].get("delta", {}).get("content") if choices else None
            if content and first_token is None:
                first_token = time.perf_counter()
    if first_token is None:
        raise RuntimeError("stream returned no content token")
    return result, (first_token - started) * 1000


def route(base_url, model, marker):
    payload = router_payload(f"지역별 매출 순위를 알려줘 #{marker}", model)
    payload["stream"] = True
    result, ttft_ms = post(base_url + "/v1/chat/completions", payload, True)
    return ttft_ms, result.get("timings", {}).get("predicted_per_second")


def throughput(base_url, model):
    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": "Repeat the token A until generation stops."}
        ],
        "max_tokens": 128,
        "temperature": 0,
        "ignore_eos": True,
        "stream": False,
    }
    result, _ = post(base_url + "/v1/chat/completions", payload)
    timings = result["timings"]
    return timings["predicted_per_second"], timings["predicted_n"]


def median(values):
    return round(statistics.median(values), 2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()

    route(args.url, args.model, "warmup")
    ttfts, route_tps = zip(
        *(route(args.url, args.model, index) for index in range(args.runs))
    )
    sustained = [throughput(args.url, args.model) for _ in range(args.runs)]
    print(
        json.dumps(
            {
                "model": args.model,
                "runs": args.runs,
                "ttft_ms": [round(value, 2) for value in ttfts],
                "ttft_median_ms": median(ttfts),
                "route_tps": [round(value, 2) for value in route_tps],
                "route_tps_median": median(route_tps),
                "sustained_tokens": [tokens for _, tokens in sustained],
                "sustained_tps": [round(tps, 2) for tps, _ in sustained],
                "sustained_tps_median": median([tps for tps, _ in sustained]),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
