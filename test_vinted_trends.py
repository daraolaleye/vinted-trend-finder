"""Offline test: runs the whole pipeline against a fake Vinted client."""
import os, random, tempfile, time
import vinted_trends as vt

class FakeClient:
    base = "https://www.vinted.co.uk"
    per_page = 96
    def search(self, query, page=1, order="newest_first", price_to=None):
        rnd = random.Random(hash((query, page)) & 0xffff)
        now = int(time.time())
        brand = query.split()[0].title()
        out = []
        for n in range(20 if page == 1 else 0):
            out.append({
                "id": abs(hash((query, n))) % 10**9,
                "title": f"{query} trainers size {rnd.choice([7, 8, 9])}",
                "item_box": {"first_line": brand, "second_line": "UK 8 · Very good"},
                "price": {"amount": str(rnd.randint(10, 120)), "currency_code": "GBP"},
                "favourite_count": rnd.randint(0, 60),
                "photo": {"url": ""},
                "path": f"/items/{n}-thing",
                "status": "Very good",
            })
        return out

def test_pipeline():
    items = vt.collect(FakeClient(), {"shoes": ["nike air max", "adidas samba"],
                                      "clothing": ["carhartt jacket"]}, 2, None)
    assert len(items) == 60
    with tempfile.TemporaryDirectory() as d:
        h = vt.History(os.path.join(d, "h.sqlite"))
        vt.analyse(items, time.time(), h)
        assert all(i.age_hours is None for i in items)  # first run: age unknown
        h.save(items, int(time.time()) - 3600)
        h.save_run(int(time.time()) - 3600, max(i.id for i in items) - 500)
        items[0].favourites += 10
        vt.analyse(items, time.time(), h)
        assert items[0].momentum == 10 and "RISING" in items[0].tags
        assert items[0].age_hours and items[0].momentum_per_hour  # estimated from ids on 2nd run
        assert items[0].url.startswith("https://www.vinted.co.uk/items/")
        assert items[0].size == "UK 8"
        items.sort(key=lambda i: i.score, reverse=True)
        assert items[0].score >= items[-1].score
        brands = vt.brand_table(items)
        assert {b["brand"] for b in brands} == {"Nike", "Adidas", "Carhartt"}
        phrases = vt.hot_phrases(items)
        assert any(p == "air max" for p, _, _ in phrases)
        vt.write_html(os.path.join(d, "r.html"), items, brands, phrases, "t")
        assert "Trending shoes" in open(os.path.join(d, "r.html")).read()

def test_price_formats():
    assert vt._money({"amount": "12.5", "currency_code": "EUR"}) == (12.5, "EUR")
    assert vt._money("9.0") == (9.0, "")
    assert vt._money(None) == (0.0, "")

if __name__ == "__main__":
    test_pipeline(); test_price_formats(); print("all tests passed")
