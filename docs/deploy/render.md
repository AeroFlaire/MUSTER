# Putting MUSTER online (always on, any phone or computer)

The app becomes a normal website with a link like `https://muster-xxxx.onrender.com/app/`. Nobody runs anything. HTTPS is provided by the host, so phone cameras work.

## Before you do this: who may host the data?

Names and keyed ID hashes (no raw IDs, no last 4) are stored. A commercial cloud host is fine for a demo with fake cards. Before putting real cadets on it, get a yes from COL Haynes and whoever owns IT or privacy review for the project. For a demo, set `MUSTER_SYNTHETIC` to `1` (below) and use only Arjo's synthetic cards.

## One-time setup (about 10 minutes)

1. **Make the database key.** In PowerShell: `python -c "import secrets; print(secrets.token_hex(32))"`. Copy the 64 characters somewhere safe (a password manager). If it is lost, the data cannot be opened. Never commit it or paste it in chat.
2. **Make a Render account** at render.com and connect your GitHub. The repo must be one your account can read. If it belongs to a team or school organization, ask an owner to approve Render, or use a private copy.
3. In Render choose **New, then Blueprint**, pick the MUSTER repo, and it reads `render.yaml`. When asked for `MUSTER_DB_KEY`, paste the key from step 1. Press **Apply**. This plan costs about $7 a month: the free plan sleeps and erases the database, so it does not work.
4. Wait a few minutes. Open the service and copy its address. Your site is that address plus `/app/`.
5. **Add the first staff.** In Render open the service, **Environment**, and copy `MUSTER_ADMIN_TOKEN`. On the site press **Admin: register people**, paste the token, and register each grader and the OIC by scanning their CAC (or a USB scanner). Cadets do not need registering.

## For a public demo with fake cards

In Render, Environment, set `MUSTER_SYNTHETIC` to `1` and delete the disk's database once (Shell: `rm /data/muster_app.db`) or create the service fresh with it set. Arjo's cards 11 (grader) and 12 (OIC) can then sign in. Do not do this with real cadets.

## Updating

Push to GitHub. Render redeploys by itself. The database lives on the disk and survives. People signed in at that moment are signed out.

## Safety notes

- The site is open to anyone who has the link, but nothing is usable without a registered CAC. Graders cannot be added without the admin token.
- Keep `MUSTER_EDIPI_KEY` and `MUSTER_DB_KEY` unchanged forever. Changing the first breaks every registration; losing the second loses the data.
- Run exactly one instance (the Dockerfile does). Sign-in tokens live in that process's memory.
