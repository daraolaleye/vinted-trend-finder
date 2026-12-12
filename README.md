# Vinted Trend Finder

Finds shoes and clothing that are getting attention on Vinted, so you can see what to buy and resell.

## Setup (on your own computer)

```bash
pip install requests
python vinted_trends.py
```

Then open `output/report.html` in your browser.

## What it measures

- **Heat**: favourites per hour since the item was listed. Vinted no longer shows when an item was listed, so the script works out listing age from the second run onwards. On the first run, heat is the number of favourites, weighted towards the newest listings.
- **Momentum**: favourites gained since your last run. Run the script again a few hours later to get this.
- **DEAL tag**: a hot item priced at least 30% below the median price for its brand.
- **Brands and hot phrases**: which brands and models ("air max", "samba og"…) are getting the most favourites.

## Examples

```bash
python vinted_trends.py --only shoes --max-price 50
python vinted_trends.py -q "jordan 4" -q "stone island jumper" --pages 3
python vinted_trends.py --domain fr
```

To change the default searches, edit `DEFAULT_QUERIES` at the top of `vinted_trends.py`.

Vinted has no official API. This script uses the site's own web endpoints at a slow rate. Use it for personal research and respect Vinted's terms.
