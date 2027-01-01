#!/usr/bin/env python3
"""Lightweight CDP reverse proxy (0.0.0.0:9223 -> 127.0.0.1:9222).

Rewrites upstream Host header for Chromium's loopback check and rewrites
`webSocketDebuggerUrl` / `devtoolsFrontendUrl` in `/json*` responses to match
the caller's incoming `Host` header. Note: host-side Docker port mapping MUST
bind 9223 to 127.0.0.1 by default.
"""
import argparse, asyncio, signal
from aiohttp import ClientSession, WSMsgType, web

MAX_WS_MSG_BYTES = 64 * 1024 * 1024


def _rewrite_json_text(body: str, target_netloc: str, public_host: str) -> str:
    return (
        body.replace(f"ws://{target_netloc}", f"ws://{public_host}")
        .replace(f"http://{target_netloc}", f"http://{public_host}")
        .replace(f"ws={target_netloc}", f"ws={public_host}")
    )


async def _proxy_ws(req: web.Request, session: ClientSession, target_netloc: str) -> web.WebSocketResponse:
    ws_server = web.WebSocketResponse(max_msg_size=MAX_WS_MSG_BYTES, autoping=True)
    await ws_server.prepare(req)
    upstream_url = f"http://{target_netloc}{req.rel_url}"
    async with session.ws_connect(
        upstream_url,
        headers={"Host": target_netloc},
        max_msg_size=MAX_WS_MSG_BYTES,
        autoping=True,
    ) as ws_client:
        async def _c2s() -> None:
            async for msg in ws_server:
                if msg.type == WSMsgType.TEXT:
                    await ws_client.send_str(msg.data)
                elif msg.type == WSMsgType.BINARY:
                    await ws_client.send_bytes(msg.data)
                elif msg.type == WSMsgType.CLOSE:
                    await ws_client.close()
                    break

        async def _s2c() -> None:
            async for msg in ws_client:
                if msg.type == WSMsgType.TEXT:
                    await ws_server.send_str(msg.data)
                elif msg.type == WSMsgType.BINARY:
                    await ws_server.send_bytes(msg.data)
                elif msg.type == WSMsgType.CLOSE:
                    await ws_server.close()
                    break

        tasks = [asyncio.create_task(_c2s()), asyncio.create_task(_s2c())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if not ws_server.closed:
                await ws_server.close()
    return ws_server


def create_app(target_host: str, target_port: int, listen_port: int) -> web.Application:
    target_netloc = f"{target_host}:{target_port}"
    app = web.Application()

    async def _on_startup(a: web.Application) -> None:
        a["client"] = ClientSession()

    async def _on_cleanup(a: web.Application) -> None:
        await a["client"].close()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    async def _handle(req: web.Request) -> web.StreamResponse:
        session: ClientSession = req.app["client"]
        if req.headers.get("Upgrade", "").lower() == "websocket":
            return await _proxy_ws(req, session, target_netloc)

        public_host = req.headers.get("Host") or f"127.0.0.1:{listen_port}"
        upstream_url = f"http://{target_netloc}{req.rel_url}"
        body_in = await req.read() if req.can_read_body else None
        async with session.request(
            req.method,
            upstream_url,
            headers={"Host": target_netloc},
            data=body_in,
            allow_redirects=False,
        ) as resp:
            raw = await resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if req.path.startswith("/json") or "json" in ctype.lower():
                txt = _rewrite_json_text(raw.decode("utf-8", errors="replace"), target_netloc, public_host)
                return web.Response(status=resp.status, text=txt, content_type="application/json")
            return web.Response(status=resp.status, body=raw, headers={"Content-Type": ctype} if ctype else None)

    app.router.add_route("*", "/{tail:.*}", _handle)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(description="MedCare headed-Chrome CDP proxy")
    ap.add_argument("--listen-host", default="0.0.0.0")
    ap.add_argument("--listen-port", type=int, default=9223)
    ap.add_argument("--target-host", default="127.0.0.1")
    ap.add_argument("--target-port", type=int, default=9222)
    args = ap.parse_args()

    app = create_app(args.target_host, args.target_port, args.listen_port)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    runner = web.AppRunner(app, access_log=None)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, args.listen_host, args.listen_port)
    loop.run_until_complete(site.start())

    stop_ev = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_ev.set)
    try:
        loop.run_until_complete(stop_ev.wait())
    finally:
        loop.run_until_complete(runner.cleanup())
        loop.close()


if __name__ == "__main__":
    main()
