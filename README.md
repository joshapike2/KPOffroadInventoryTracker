# Shop Inventory

Inventory for the products you stock yourself, kept up to date by your Shopify orders.

- **Brands** are either *stocked* or *drop-shipped*. Orders for drop-ship brands are ignored.
- **Items** are *products* (sold on Shopify, matched by variant ID or SKU) or *parts*.
  A product can have a parts list.
- **New Shopify order** → finished stock goes down. If the product is *made to order*,
  its parts go down instead.
- **Cancelled order** → the stock is put back.
- **Build** a product → finished stock goes up and its parts go down.
- Receive, remove, physical counts, reorder points, low-stock list, full history of every change.
- **Read-only with Shopify:** it reads products and orders, and never changes stock, products or
  orders in your store. Its only other request is asking Shopify to notify it about orders (webhooks).

## Run it on your PC

```powershell
cd C:\Users\Josh\source\shop-inventory
.\.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env      # then fill in what you have
.\.venv\Scripts\python wsgi.py
```

Open http://localhost:5000. Without `DATABASE_URL` it uses `instance\inventory.db`.
Run the tests with `.\.venv\Scripts\python -m pytest`.

Webhooks can't reach your PC, but **Shopify → Sync orders now** pulls the orders in instead.

## Connect Shopify

1. In the Shopify **Dev Dashboard** (dev.shopify.com), create an app owned by the same
   organization as your store.
2. Give it these Admin API scopes: `read_products`, `read_orders`, `read_inventory`.
   It needs no write scopes. Release a version and install it on your store.
3. Copy the app's **Client ID** and **Client secret** into `SHOPIFY_CLIENT_ID` and
   `SHOPIFY_CLIENT_SECRET`, and set `SHOPIFY_SHOP` to `your-store.myshopify.com`.
   If you already have an `shpat_…` Admin API token, put it in `SHOPIFY_ADMIN_TOKEN` instead.
4. In the app: **Shopify → Test connection**, then **Load products from Shopify**. Tick the
   vendors you stock and untick the drop-ship ones.
5. Once deployed: **Register webhooks**.

## Deploy (free)

1. **Database:** this folder is linked to the Neon project *KPOffroad Inventory Tracker*
   (`cool-violet-45342031`, branch `production`). `neon init` wrote its `DATABASE_URL` into
   `.env`, and running the app locally already uses it. For Render, copy that same `DATABASE_URL`
   value from `.env`. To refresh `.env` from Neon, run `neon env pull`.
2. **Code on GitHub:** put this folder in a private GitHub repository. GitHub Desktop is the
   easiest way. `.env` is ignored, so your secrets stay out of the repository.
3. **Render:** go to render.com, choose New → Blueprint and pick the repo. `render.yaml`
   sets everything up. Fill in `APP_PASSWORD`, `DATABASE_URL`, `SHOPIFY_*`, and
   `APP_URL` (the `https://….onrender.com` address Render gives you).
4. Open the site, log in, and register webhooks from the Shopify page.

Render's free tier sleeps after about 15 minutes idle, and the first request wakes it in
under a minute. Shopify retries webhooks that time out, and duplicate orders are never
counted twice. If you want orders to land instantly every time, the $7/month tier doesn't sleep.

## How it handles the edge cases

- Each Shopify order is recorded once, so retries and **Sync orders now** never double-deduct.
- Order sync never looks back before the moment tracking started, because orders placed
  before then are already reflected in the starting counts.
- Stock can go negative, for example when you sell something you haven't logged yet. It
  shows up red on the dashboard instead of the order being rejected.
- Refunds with restock aren't automatic. Use **Receive** on the item.
