"""长录屏模块后端：提供模块能力探测，实际录制由桌面端原生能力执行。"""

from fastapi import APIRouter


def register_fastapi_routes(app, mod_id):
    router = APIRouter(prefix=f"/api/mod/{mod_id}")

    @router.get("/status")
    def status():
        return {
            "success": True,
            "data": {
                "mod_id": mod_id,
                "desktop_capability": "screenRecorder",
                "platforms": ["win32", "darwin"],
            },
        }

    app.include_router(router)


def mod_init():
    pass
