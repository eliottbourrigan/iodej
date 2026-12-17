"""Pages collègues : connexion, swipe, résultats, historique."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .. import codes, config, daily, db, images, push
from ..auth import clear_all_cookies, optional_user, require_user, set_cookie
from ..grouping import make_groups
from ..web import is_htmx, render

router = APIRouter()

TABS = {"choix": "Restos", "groupes": "Suggestion", "chat": "Chat", "historique": "Historique"}
OPEN_TABS = {"chat", "historique"}  # accessibles sans avoir fini de swiper
CHAT_LIMIT = 150


# --------------------------------------------------------------------------- helpers

def _swipe_state(conn, user_id: int, day: str):
    """Paquet de cartes à swiper : repas IODA du jour puis tirage.
    Seul le tirage conditionne l'accès aux résultats (un événement ajouté en cours
    de journée ne re-verrouille personne)."""
    shortlist = daily.get_shortlist(conn, day)
    deck_all = [*daily.get_events(conn, day), *shortlist]
    swiped = {
        r["restaurant_id"]: bool(r["liked"])
        for r in conn.execute(
            "SELECT restaurant_id, liked FROM swipes WHERE day = ? AND user_id = ?", (day, user_id)
        )
    }
    deck = [r for r in deck_all if r["id"] not in swiped]
    remaining = [r for r in shortlist if r["id"] not in swiped]
    return deck_all, swiped, deck, remaining


def _my_meal(conn, user_id: int, day: str):
    return conn.execute(
        "SELECT r.* FROM meals m JOIN restaurants r ON r.id = m.restaurant_id "
        "WHERE m.day = ? AND m.user_id = ?", (day, user_id)
    ).fetchone()


def _is_out(meal) -> bool:
    return meal is not None and meal["kind"] in db.SPECIALS


def _set_meal(conn, user_id: int, day: str, restaurant_id: int) -> None:
    conn.execute(
        "INSERT INTO meals(day, user_id, restaurant_id) VALUES (?, ?, ?) "
        "ON CONFLICT(day, user_id) DO UPDATE SET restaurant_id = excluded.restaurant_id",
        (day, user_id, restaurant_id),
    )


def _can_lunch_at(conn, restaurant_id: int, day: str) -> bool:
    """Choix final possible : une proposition du jour, ou n'importe quel resto connu
    (catalogue ou non encore validé)."""
    r = conn.execute("SELECT kind, status, event_date FROM restaurants WHERE id = ?",
                     (restaurant_id,)).fetchone()
    if r is None:
        return False
    if r["kind"] == "event":
        return r["event_date"] == day
    return r["kind"] == "restaurant" and r["status"] in ("active", "pending")


def _day_overview(conn, day: str):
    """Qui s'intéresse à quoi (swipes), qui déjeune où (choix final), qui a fini."""
    options = daily.get_options(conn, day)
    ids = {r["id"] for r in options}
    shortlist_ids = set(daily.get_shortlist_ids(conn, day))
    users = conn.execute("SELECT * FROM users ORDER BY name COLLATE NOCASE").fetchall()
    users_by_id = {u["id"]: u for u in users}
    likes: dict[int, set[int]] = {}
    counts: dict[int, int] = {}
    for s in conn.execute("SELECT user_id, restaurant_id, liked FROM swipes WHERE day = ?", (day,)):
        if s["restaurant_id"] not in ids or s["user_id"] not in users_by_id:
            continue
        if s["restaurant_id"] in shortlist_ids:
            counts[s["user_id"]] = counts.get(s["user_id"], 0) + 1
        if s["liked"]:
            likes.setdefault(s["user_id"], set()).add(s["restaurant_id"])
    meals, absent = {}, []
    for m in conn.execute(
        "SELECT m.user_id, m.restaurant_id, r.kind FROM meals m "
        "JOIN restaurants r ON r.id = m.restaurant_id WHERE m.day = ?", (day,)
    ):
        if m["user_id"] not in users_by_id:
            continue
        meals[m["user_id"]] = m["restaurant_id"]
        if m["kind"] in db.SPECIALS:
            absent.append((users_by_id[m["user_id"]], m["kind"]))
    absent_ids = {u["id"] for u, _ in absent}
    for uid in absent_ids:  # pas là ce midi : exclu des groupes
        likes.pop(uid, None)
    n = len(shortlist_ids)
    present = [u for u in users if u["id"] not in absent_ids]
    finished = [u for u in present if n and (counts.get(u["id"], 0) >= n or u["id"] in meals)]
    in_progress = [u for u in present if u not in finished and counts.get(u["id"], 0) > 0]
    waiting = [u for u in present if u not in finished and u not in in_progress]
    eaters: dict[int, list] = {}
    for uid, rid in meals.items():
        eaters.setdefault(rid, []).append(users_by_id[uid])
    return dict(options=options, users_by_id=users_by_id, likes=likes, finished=finished,
                in_progress=in_progress, waiting=waiting, meals=meals, absent=absent,
                present_count=len(present), eaters=eaters, shortlist_ids=shortlist_ids)


# --------------------------------------------------------------------------- auth

@router.get("/login")
def login_page(request: Request, conn=Depends(db.get_db), user=Depends(optional_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    users = conn.execute("SELECT id, name FROM users ORDER BY name COLLATE NOCASE").fetchall()
    return render(request, "login.html", users=users, error=None, selected=None)


@router.post("/login")
def login(request: Request, user_id: int = Form(0), code: str = Form(""), conn=Depends(db.get_db)):
    users = conn.execute("SELECT id, name FROM users ORDER BY name COLLATE NOCASE").fetchall()
    access = db.get_setting(conn, "access_code") or ""
    error = None
    if not any(u["id"] == user_id for u in users):
        error = "Choisis ton prénom !"
    elif not codes.matches(code, access):
        error = "Code d'accès incorrect"
    if error:
        return render(request, "login.html", status_code=400 if not is_htmx(request) else 200,
                      users=users, error=error, selected=user_id)
    resp = Response(status_code=204, headers={"HX-Redirect": "/"}) if is_htmx(request) \
        else RedirectResponse("/", status_code=303)
    set_cookie(resp, config.USER_COOKIE, str(user_id))
    set_cookie(resp, config.KEY_COOKIE, codes.fingerprint(access))
    return resp


@router.get("/logout")
def logout(request: Request):
    resp = RedirectResponse("/login", status_code=303)
    clear_all_cookies(request, resp)
    return resp


# --------------------------------------------------------------------------- swipe

@router.get("/")
def home(conn=Depends(db.get_db), user=Depends(require_user)):
    day = daily.today()
    if _my_meal(conn, user["id"], day):
        return RedirectResponse("/resultats", status_code=303)
    _, swiped, deck, remaining = _swipe_state(conn, user["id"], day)
    if not swiped:  # premier passage du jour : « Ce midi, tu… »
        return RedirectResponse("/ce-midi", status_code=303)
    return RedirectResponse("/swipe" if remaining else "/resultats", status_code=303)


@router.get("/ce-midi")
def today_page(request: Request, conn=Depends(db.get_db), user=Depends(require_user)):
    day = daily.today()
    meal = _my_meal(conn, user["id"], day)
    _, swiped, _, _ = _swipe_state(conn, user["id"], day)
    current = meal["kind"] if _is_out(meal) else ("resto" if swiped or meal else None)
    return render(request, "today.html", user=user, day=day, current=current, meal=meal,
                  specials=db.special_rows(conn), active="swipe")


@router.post("/api/status")
def api_status(choice: str = Form(...), conn=Depends(db.get_db), user=Depends(require_user)):
    day = daily.today()
    if choice in db.SPECIALS:
        _set_meal(conn, user["id"], day, db.special_id(conn, choice))
        return RedirectResponse("/resultats?tab=choix", status_code=303)
    # « Choisir un restaurant » : on annule un éventuel statut d'absence.
    meal = _my_meal(conn, user["id"], day)
    if _is_out(meal):
        conn.execute("DELETE FROM meals WHERE day = ? AND user_id = ?", (day, user["id"]))
    _, _, _, remaining = _swipe_state(conn, user["id"], day)
    return RedirectResponse("/swipe" if remaining else "/resultats?tab=choix", status_code=303)


@router.get("/swipe")
def swipe_page(request: Request, conn=Depends(db.get_db), user=Depends(require_user)):
    day = daily.today()
    deck_all, swiped, deck, _ = _swipe_state(conn, user["id"], day)
    if deck_all and not deck:
        return RedirectResponse("/resultats", status_code=303)
    done = sum(1 for r in deck_all if r["id"] in swiped)
    return render(request, "swipe.html", user=user, day=day, shortlist=deck_all,
                  remaining=deck, done=done, active="swipe")


@router.post("/api/swipe")
def api_swipe(restaurant_id: int = Form(...), liked: int = Form(...),
              conn=Depends(db.get_db), user=Depends(require_user)):
    day = daily.today()
    deck_all, _, _, _ = _swipe_state(conn, user["id"], day)
    if restaurant_id not in {r["id"] for r in deck_all}:
        # La journée a peut-être changé pendant que l'appli était ouverte.
        return JSONResponse({"error": "stale", "redirect": "/swipe"}, status_code=409)
    conn.execute(
        "INSERT INTO swipes(day, user_id, restaurant_id, liked) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(day, user_id, restaurant_id) DO UPDATE SET liked = excluded.liked",
        (day, user["id"], restaurant_id, 1 if liked else 0),
    )
    _, _, deck, _ = _swipe_state(conn, user["id"], day)
    return {"remaining": len(deck)}


@router.post("/api/swipes/reset")
def api_reset_swipes(conn=Depends(db.get_db), user=Depends(require_user)):
    day = daily.today()
    conn.execute("DELETE FROM swipes WHERE day = ? AND user_id = ?", (day, user["id"]))
    return Response(status_code=204, headers={"HX-Redirect": "/swipe"})


# --------------------------------------------------------------------------- résultats

def _locked(conn, user_id: int, day: str) -> int:
    """Nombre de cartes à swiper avant de voir les résultats (0 si déjà un choix du jour)."""
    if _my_meal(conn, user_id, day):
        return 0
    return len(_swipe_state(conn, user_id, day)[3])


@router.get("/resultats")
def results_page(request: Request, tab: str = "choix", conn=Depends(db.get_db),
                 user=Depends(require_user)):
    tab = tab if tab in TABS else "choix"
    day = daily.today()
    return render(request, "results.html", user=user, tab=tab, tabs=TABS, day=day,
                  locked=bool(_locked(conn, user["id"], day)), active=tab)


def _my_lunch_ctx(conn, ov, user_id: int) -> dict:
    """Bandeau « Mon déjeuner » : resto retenu (et avec qui) ou statut du jour."""
    rid = ov["meals"].get(user_id)
    meal = conn.execute("SELECT * FROM restaurants WHERE id = ?", (rid,)).fetchone() if rid else None
    mates = [u for u in ov["eaters"].get(rid, []) if u["id"] != user_id] if rid else []
    return dict(my_meal=rid, my_lunch=meal, lunch_mates=mates,
                my_status=meal["kind"] if _is_out(meal) else None)


@router.get("/partials/{tab}")
def results_partial(request: Request, tab: str, refresh: int = 0, conn=Depends(db.get_db),
                    user=Depends(require_user)):
    if tab not in TABS:
        return Response(status_code=404)
    day = daily.today()
    ctx = dict(user=user, day=day, refresh=bool(refresh), specials=db.special_rows(conn))

    if tab == "historique":
        return render(request, "partials/historique.html", **ctx, history=_history(conn, user["id"]))
    if tab == "chat":
        return render(request, "partials/chat.html", **ctx, **_chat_ctx(conn, user["id"], day))

    remaining = _locked(conn, user["id"], day)
    if remaining:
        return render(request, "partials/locked.html", **ctx, remaining=remaining)

    ov = _day_overview(conn, day)
    ctx.update(ov, **_my_lunch_ctx(conn, ov, user["id"]))
    me = user["id"]
    order = lambda u: (u["id"] != me, u["name"].lower())  # noqa: E731 — moi d'abord
    if tab == "choix":
        added_by = {u["id"]: u for u in ov["users_by_id"].values()}
        rows = []
        for r in ov["options"]:
            likers = sorted((ov["users_by_id"][u] for u, rs in ov["likes"].items() if r["id"] in rs), key=order)
            eaters = sorted(ov["eaters"].get(r["id"], []), key=order)
            extra = r["kind"] == "restaurant" and r["id"] not in ov["shortlist_ids"]
            by = (added_by.get(r["added_by"]) or (eaters[0] if eaters else None)) if extra else None
            rows.append(dict(r=r, likers=likers, eaters=eaters, extra=extra, by=by))
        rows.sort(key=lambda x: (x["r"]["kind"] != "event", x["r"]["id"] != ctx["my_meal"],
                                 -len(x["eaters"]), -len(x["likers"])))
        return render(request, "partials/choix.html", **ctx, rows=rows)

    groups = make_groups(ov["likes"], seed=day)
    restaurants = {r["id"]: r for r in ov["options"]}
    grouped = []
    for g in groups:
        members = sorted((ov["users_by_id"][u] for u in g.user_ids), key=order)
        grouped.append((restaurants[g.restaurant_id], members, me in g.user_ids))
    grouped.sort(key=lambda x: not x[2])  # mon groupe en premier
    no_like = [u for u in ov["finished"] if u["id"] not in ov["likes"] and u["id"] not in ov["meals"]]
    return render(request, "partials/groupes.html", **ctx, groups=grouped, no_like=no_like)


def _history(conn, user_id: int):
    days = daily.last_days()
    rows = conn.execute(
        f"SELECT m.day, r.* FROM meals m JOIN restaurants r ON r.id = m.restaurant_id "
        f"WHERE m.user_id = ? AND m.day IN ({','.join('?' * len(days))})",
        (user_id, *days),
    ).fetchall()
    by_day = {r["day"]: r for r in rows}
    out = []
    for d in days:
        resto = by_day.get(d)
        mates = []
        if resto and resto["kind"] not in db.SPECIALS:
            mates = conn.execute(
                "SELECT u.* FROM meals m JOIN users u ON u.id = m.user_id "
                "WHERE m.day = ? AND m.restaurant_id = ? AND m.user_id != ? ORDER BY u.name",
                (d, resto["id"], user_id),
            ).fetchall()
        out.append((d, resto, mates))
    return out


# --------------------------------------------------------------------------- choix final

@router.post("/api/meal")
def api_meal(request: Request, restaurant_id: int = Form(...), tab: str = Form("choix"),
             next: str = Form(""), conn=Depends(db.get_db), user=Depends(require_user)):
    """« Je déjeune ici » : un seul choix final par jour ; re-cliquer l'annule."""
    day = daily.today()
    if _can_lunch_at(conn, restaurant_id, day):
        current = _my_meal(conn, user["id"], day)
        if current and current["id"] == restaurant_id:
            conn.execute("DELETE FROM meals WHERE day = ? AND user_id = ?", (day, user["id"]))
        else:
            _set_meal(conn, user["id"], day, restaurant_id)
    if next.startswith("/") and not next.startswith("//"):
        return RedirectResponse(next, status_code=303)
    return results_partial(request, tab if tab in ("choix", "groupes") else "choix", 1, conn, user)


def _find_by_name(conn, name: str):
    """Restaurant existant du même nom (sans tenir compte de la casse ni des espaces)."""
    return conn.execute(
        "SELECT * FROM restaurants WHERE kind = 'restaurant' AND status != 'rejected' "
        "AND lower(trim(name)) = lower(trim(?))", (name,)
    ).fetchone()


@router.get("/restos/autre")
def other_page(request: Request, conn=Depends(db.get_db), user=Depends(require_user)):
    return render(request, "other.html", user=user, day=daily.today(), active="choix")


@router.get("/restos/search")
def search_partial(request: Request, q: str = "", conn=Depends(db.get_db), user=Depends(require_user)):
    q = q.strip()[:80]
    rows = conn.execute(
        "SELECT * FROM restaurants WHERE kind = 'restaurant' AND status = 'active' "
        "AND name LIKE ? ORDER BY name COLLATE NOCASE LIMIT 30", (f"%{q}%",)
    ).fetchall()
    exact = bool(q) and any(r["name"].strip().lower() == q.lower() for r in rows)
    return render(request, "partials/search.html", rows=rows, q=q, exact=exact,
                  my_meal=(_my_meal(conn, user["id"], daily.today()) or {"id": None})["id"])


@router.post("/api/meal/new")
def api_meal_new(name: str = Form(""), conn=Depends(db.get_db), user=Depends(require_user)):
    """Je déjeune dans un resto pas encore référencé : sélectionnable tout de suite,
    proposé à l'admin pour entrer au catalogue."""
    name = " ".join(name.split())[:80]
    if not name:
        return RedirectResponse("/restos/autre", status_code=303)
    existing = _find_by_name(conn, name)
    if existing:
        rid = existing["id"]
    else:
        rid = conn.execute(
            "INSERT INTO restaurants(name, status, active, added_by) VALUES (?, 'pending', 0, ?)",
            (name, user["id"]),
        ).lastrowid
    _set_meal(conn, user["id"], daily.today(), rid)
    return RedirectResponse("/resultats?tab=choix", status_code=303)


# --------------------------------------------------------------------------- proposer un resto

@router.get("/restos/proposer")
def propose_page(request: Request, ok: int = 0, user=Depends(require_user)):
    return render(request, "propose.html", user=user, day=daily.today(), active="choix",
                  ok=bool(ok), error=None, resto_name="")


@router.post("/restos/proposer")
async def propose(request: Request, name: str = Form(""), photo: UploadFile | None = File(None),
                  conn=Depends(db.get_db), user=Depends(require_user)):
    name = " ".join(name.split())[:80]

    def fail(error: str):
        return render(request, "propose.html", status_code=400, user=user, day=daily.today(),
                      active="choix", ok=False, error=error, resto_name=name)

    if not name:
        return fail("Donne au moins le nom du restaurant.")
    existing = _find_by_name(conn, name)
    if existing:
        return fail("Ce restaurant est déjà référencé." if existing["status"] == "active"
                    else "Ce restaurant a déjà été proposé : il attend la validation de l'admin.")
    try:
        photo_name = await images.save_upload(photo)
    except images.InvalidImage as exc:
        return fail(str(exc))
    conn.execute(
        "INSERT INTO restaurants(name, photo, status, active, added_by) VALUES (?, ?, 'pending', 0, ?)",
        (name, photo_name, user["id"]),
    )
    return RedirectResponse("/restos/proposer?ok=1", status_code=303)


# --------------------------------------------------------------------------- chat

def _local(ts: str) -> datetime:
    return datetime.fromisoformat(ts).replace(tzinfo=timezone.utc).astimezone(config.TIMEZONE)


def _chat_ctx(conn, user_id: int, day: str) -> dict:
    rows = conn.execute(
        "SELECT * FROM (SELECT m.*, u.name, u.photo FROM messages m JOIN users u ON u.id = m.user_id "
        "ORDER BY m.id DESC LIMIT ?) ORDER BY id", (CHAT_LIMIT,)
    ).fetchall()
    # Pictogramme : choix du jour de chaque auteur (actualisé à chaque rafraîchissement).
    choice = {
        r["user_id"]: r for r in conn.execute(
            "SELECT m.user_id, r.id, r.name, r.kind FROM meals m JOIN restaurants r ON r.id = m.restaurant_id "
            "WHERE m.day = ?", (day,))
    }
    mine = choice.get(user_id)
    messages = []
    for r in rows:
        t = _local(r["created_at"])
        c = choice.get(r["user_id"])
        same = bool(c and mine and c["id"] == mine["id"] and c["kind"] not in db.SPECIALS
                    and r["user_id"] != user_id)
        messages.append(dict(m=r, day=t.date().isoformat(), time=t.strftime("%H:%M"),
                             choice=c, same=same, me=r["user_id"] == user_id))
    return dict(messages=messages, my_choice=mine)


@router.get("/chat/log")
def chat_log(request: Request, conn=Depends(db.get_db), user=Depends(require_user)):
    return render(request, "partials/chat_log.html", user=user,
                  **_chat_ctx(conn, user["id"], daily.today()))


@router.post("/api/chat")
def api_chat(request: Request, body: str = Form(""), conn=Depends(db.get_db), user=Depends(require_user)):
    body = body.strip()[:500]
    if body:
        conn.execute("INSERT INTO messages(user_id, body) VALUES (?, ?)", (user["id"], body))
    return chat_log(request, conn, user)


# --------------------------------------------------------------------------- notifications

@router.get("/api/push/key")
def api_push_key(conn=Depends(db.get_db), user=Depends(require_user)):
    return {"key": push.public_key(conn)}


@router.post("/api/push/subscribe")
async def api_push_subscribe(request: Request, conn=Depends(db.get_db), user=Depends(require_user)):
    sub = await request.json()
    if not isinstance(sub, dict) or not str(sub.get("endpoint", "")).startswith("https://") \
            or not isinstance(sub.get("keys"), dict) \
            or not sub["keys"].get("p256dh") or not sub["keys"].get("auth"):
        return JSONResponse({"error": "abonnement invalide"}, status_code=400)
    push.subscribe(conn, user["id"], sub)
    return {"ok": True}


@router.post("/api/push/unsubscribe")
async def api_push_unsubscribe(request: Request, conn=Depends(db.get_db), user=Depends(require_user)):
    data = await request.json()
    push.unsubscribe(conn, str(data.get("endpoint", "")))
    return {"ok": True}
