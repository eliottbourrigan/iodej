"""EVOL-01 à EVOL-06."""
from datetime import date

from app import daily, db


def setup(conn, n_restos=12, users=("Alice", "Bob", "Chloé")):
    conn.executemany("INSERT INTO restaurants(name) VALUES (?)", [(f"R{i}",) for i in range(n_restos)])
    conn.executemany("INSERT INTO users(name) VALUES (?)", [(u,) for u in users])


def login(client, conn, uid):
    client.cookies.clear()
    r = client.post("/login", data={"user_id": uid, "code": db.get_setting(conn, "access_code")},
                    follow_redirects=False)
    assert r.status_code == 303


def admin(client, conn):
    client.cookies.clear()
    client.post("/admin/login", data={"code": db.get_setting(conn, "admin_code")})


def swipe_all(client, conn, liked=0):
    for rid in daily.get_shortlist_ids(conn):
        client.post("/api/swipe", data={"restaurant_id": rid, "liked": liked})


# ---------------------------------------------------------------- EVOL-01 chat

def test_chat_history_dates_and_same_resto_picto(client, conn):
    setup(conn)
    ids = daily.get_shortlist_ids(conn)
    login(client, conn, 2)
    client.post("/api/meal", data={"restaurant_id": ids[0]})
    client.post("/api/chat", data={"body": "On va au R ?"})
    conn.execute("INSERT INTO messages(user_id, body, created_at) VALUES (2, 'vieux message', '2020-01-06 11:00:00')")

    login(client, conn, 1)  # Alice : chat accessible sans avoir swipé
    assert "Pas si vite" not in client.get("/partials/chat").text
    client.post("/api/meal", data={"restaurant_id": ids[0]})
    log = client.get("/chat/log").text
    assert "On va au R ?" in log and "vieux message" in log  # pas de remise à zéro
    assert "Aujourd" in log and "6 janv." in log               # séparateurs de jour
    assert "même resto" in log                                 # Bob déjeune au même endroit
    client.post("/api/meal", data={"restaurant_id": ids[1]})   # Alice change de resto
    assert "même resto" not in client.get("/chat/log").text
    r = client.post("/api/chat", data={"body": "<script>x</script>"})
    assert "<script>x" not in r.text and "&lt;script&gt;" in r.text


# ---------------------------------------------------------------- EVOL-02 repas IODA

def test_event_first_selectable_editable(client, conn):
    setup(conn)
    admin(client, conn)
    today = daily.today()
    r = client.post("/admin/evenements/save", data={"name": "Raclette IODA", "event_date": today,
                                                    "place": "Salle B", "description": "Fromage !"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert client.post("/admin/evenements/save", data={"name": "Sans date"}).status_code == 400
    ev = conn.execute("SELECT * FROM restaurants WHERE kind = 'event'").fetchone()
    assert "Raclette IODA" in client.get("/admin/evenements").text
    # pas dans le tirage
    assert ev["id"] not in daily.get_shortlist_ids(conn)

    login(client, conn, 1)
    deck = client.get("/swipe").text
    assert deck.index("Raclette IODA") > deck.index("R")  # carte du dessus = dernière du DOM
    swipe_all(client, conn)
    choix = client.get("/partials/choix").text
    cards = choix.split("option-card")
    assert "Raclette IODA" in cards[1]  # première carte de la liste
    assert "Salle B" in choix and "Repas IODA" in choix
    client.post("/api/meal", data={"restaurant_id": ev["id"]})
    assert conn.execute("SELECT restaurant_id FROM meals WHERE user_id = 1").fetchone()[0] == ev["id"]

    admin(client, conn)
    client.post("/admin/evenements/save", data={"item_id": ev["id"], "name": "Raclette XXL",
                                               "event_date": today, "place": "Salle C"})
    assert conn.execute("SELECT place FROM restaurants WHERE id = ?", (ev["id"],)).fetchone()[0] == "Salle C"
    client.post(f"/admin/evenements/{ev['id']}/delete")
    assert conn.execute("SELECT COUNT(*) FROM restaurants WHERE kind = 'event'").fetchone()[0] == 0


def test_event_other_day_not_shown(client, conn):
    setup(conn)
    admin(client, conn)
    client.post("/admin/evenements/save", data={"name": "Pot de fin d'année", "event_date": "2099-12-24"})
    login(client, conn, 1)
    assert "Pot de fin" not in client.get("/swipe").text


# ---------------------------------------------------------------- EVOL-03 Noël

def test_christmas_theme_toggle(client, conn):
    setup(conn)
    assert "theme-noel" not in client.get("/login").text
    admin(client, conn)
    client.post("/admin/theme", data={"theme": "noel"})
    page = client.get("/login").text
    assert "theme-noel" in page and "snow" in page
    client.post("/admin/theme", data={"theme": ""})
    assert "theme-noel" not in client.get("/login").text


# ---------------------------------------------------------------- EVOL-04 resto hors tirage

def test_pick_restaurant_outside_shortlist(client, conn):
    setup(conn, n_restos=15)
    shortlist = daily.get_shortlist_ids(conn)
    other = conn.execute(f"SELECT id, name FROM restaurants WHERE kind = 'restaurant' AND id NOT IN "
                         f"({','.join('?' * len(shortlist))}) LIMIT 1", shortlist).fetchone()
    login(client, conn, 1)
    assert other["name"] in client.get(f"/restos/search?q={other['name']}").text
    r = client.post("/api/meal", data={"restaurant_id": other["id"], "next": "/resultats?tab=choix"},
                    follow_redirects=False)
    assert r.headers["location"] == "/resultats?tab=choix"
    # Bob le voit dans les restos du jour et peut le rejoindre, sans doublon
    login(client, conn, 2)
    swipe_all(client, conn)
    choix = client.get("/partials/choix").text
    assert choix.count(f">{other['name']} <") + choix.count(f">{other['name']}<") >= 1
    assert "hors tirage" in choix and "par Alice" in choix
    client.post("/api/meal", data={"restaurant_id": other["id"]})
    opts = [r["id"] for r in daily.get_options(conn)]
    assert opts.count(other["id"]) == 1
    assert conn.execute("SELECT COUNT(*) FROM meals WHERE restaurant_id = ?", (other["id"],)).fetchone()[0] == 2


def test_unreferenced_restaurant_selectable_and_pending(client, conn):
    setup(conn)
    login(client, conn, 1)
    assert "n'est pas dans IODEJ" in client.get("/restos/search?q=Chez Momo").text
    client.post("/api/meal/new", data={"name": "  Chez   Momo "})
    row = conn.execute("SELECT * FROM restaurants WHERE name = 'Chez Momo'").fetchone()
    assert row["status"] == "pending" and row["added_by"] == 1
    assert row["id"] not in daily.get_shortlist_ids(conn)
    login(client, conn, 2)  # même nom, autre casse : pas de doublon
    client.post("/api/meal/new", data={"name": "chez momo"})
    assert conn.execute("SELECT COUNT(*) FROM restaurants WHERE lower(name) = 'chez momo'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM meals WHERE restaurant_id = ?", (row["id"],)).fetchone()[0] == 2
    assert "Chez Momo" not in client.get("/restos/search?q=").text  # pas au catalogue tant que non validé


# ---------------------------------------------------------------- EVOL-05 parcours

def test_final_choice_is_explicit_and_unique(client, conn):
    setup(conn)
    login(client, conn, 1)
    page = client.get("/ce-midi").text
    assert "Choisis un restaurant" in page and "apporté mon repas" in page
    swipe_all(client, conn, liked=1)
    ids = daily.get_shortlist_ids(conn)
    choix = client.get("/partials/choix").text
    assert "Pas encore choisi" in choix and "Je déjeune ici" in choix
    r = client.post("/api/meal", data={"restaurant_id": ids[0], "tab": "choix"})
    assert "✔ Je déjeune à" in r.text and "✔ Mon déjeuner" in r.text
    client.post("/api/meal", data={"restaurant_id": ids[1]})
    assert conn.execute("SELECT COUNT(*) FROM meals WHERE user_id = 1").fetchone()[0] == 1
    # un statut d'absence remplace le resto ; « Choisis un restaurant » l'annule
    client.post("/api/status", data={"choice": "remote"})
    assert "télétravail" in client.get("/partials/choix").text
    r = client.post("/api/status", data={"choice": "resto"}, follow_redirects=False)
    assert r.headers["location"] == "/resultats?tab=choix"
    assert conn.execute("SELECT COUNT(*) FROM meals WHERE user_id = 1").fetchone()[0] == 0


def test_choice_unlocks_results_without_swiping(client, conn):
    setup(conn)
    login(client, conn, 1)
    assert "Pas si vite" in client.get("/partials/choix").text
    rid = conn.execute("SELECT id FROM restaurants WHERE kind = 'restaurant' LIMIT 1").fetchone()[0]
    client.post("/api/meal", data={"restaurant_id": rid, "next": "/"})
    assert "Pas si vite" not in client.get("/partials/choix").text


# ---------------------------------------------------------------- EVOL-06 propositions

def test_propose_validate_reject(client, conn):
    setup(conn)
    login(client, conn, 1)
    r = client.post("/restos/proposer", data={"name": "Le Petit Zinc"}, follow_redirects=False)
    assert r.headers["location"] == "/restos/proposer?ok=1"
    assert client.post("/restos/proposer", data={"name": "le petit zinc"}).status_code == 400
    assert client.post("/restos/proposer", data={"name": "R1"}).status_code == 400
    client.post("/restos/proposer", data={"name": "Burger Nul"})
    zinc = conn.execute("SELECT * FROM restaurants WHERE name = 'Le Petit Zinc'").fetchone()
    nul = conn.execute("SELECT * FROM restaurants WHERE name = 'Burger Nul'").fetchone()
    assert zinc["status"] == "pending"

    admin(client, conn)
    lst = client.get("/admin/restaurants").text
    assert "À valider" in lst and "Proposé par Alice" in lst
    assert "à valider" in client.get("/admin").text
    client.post("/admin/restaurants/save", data={"item_id": zinc["id"], "name": "Au Petit Zinc"})
    client.post(f"/admin/restaurants/{zinc['id']}/validate")
    client.post(f"/admin/restaurants/{nul['id']}/reject")
    zinc = conn.execute("SELECT * FROM restaurants WHERE id = ?", (zinc["id"],)).fetchone()
    assert (zinc["name"], zinc["status"], zinc["active"]) == ("Au Petit Zinc", "active", 1)
    assert conn.execute("SELECT status FROM restaurants WHERE id = ?", (nul["id"],)).fetchone()[0] == "rejected"
    login(client, conn, 2)
    search = client.get("/restos/search?q=").text
    assert "Au Petit Zinc" in search and "Burger Nul" not in search


def test_lunchbox_label_migrated(conn):
    row = conn.execute("SELECT name, description FROM restaurants WHERE kind = 'lunchbox'").fetchone()
    assert row["description"] == "J'ai apporté mon repas"
