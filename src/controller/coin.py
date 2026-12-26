import season


class Controller(wiz.controller("user")):
    def __init__(self):
        super().__init__()
        uid = wiz.session.get("id")
        user = wiz.model("struct").user.get(id=uid) if uid else None
        role = str((user or {}).get("role", "") or "").lower()
        email = str((user or {}).get("email", "") or "").strip().lower()
        if not (role == "admin"):
            wiz.response.status(403, message="코인 자동매매는 관리자 전용 기능입니다.")
