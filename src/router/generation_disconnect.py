import asyncio
from contextlib import suppress


class GenerationDisconnectMiddleware:
    """Cancel queued and running work after the generation client disconnects."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or scope.get("method") != "POST" or not (
            path in ("/antigravity/v1/chat/completions", "/antigravity/v1/messages")
            or (path.startswith("/antigravity/") and path.endswith((":generateContent", ":streamGenerateContent")))
            or path.startswith("/creds/test/")
        ):
            await self.app(scope, receive, send)
            return

        disconnected = asyncio.Event()
        request_task = asyncio.current_task()
        watcher = None
        response_done = False

        async def watch_disconnect():
            while (await receive())["type"] != "http.disconnect":
                pass
            disconnected.set()
            if not response_done:
                request_task.cancel()

        async def read_body():
            nonlocal watcher
            if watcher is not None:
                await disconnected.wait()
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body"):
                watcher = asyncio.create_task(watch_disconnect())
            return message

        async def send_response(message):
            nonlocal response_done
            if message["type"] == "http.response.body" and not message.get("more_body"):
                response_done = True
            await send(message)

        try:
            await self.app(scope, read_body, send_response)
        except asyncio.CancelledError:
            if not disconnected.is_set():
                raise
        finally:
            if watcher is not None:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
