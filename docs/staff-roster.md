# Staff roster

## Admin

Run `python manage.py migrate` from `mono/`. The backend container also runs migrations on startup. Install the updated requirements so Django can validate the uploaded images.

Open `/api/admin/staff/staffmember/` and add a staff member. Enter their name, optionally upload a JPEG, PNG or WebP portrait, and optionally enter a quote. Add a row for each team under Staff memberships and set that team's role to member or lead. A person can lead one team and belong to another as a member. The admin requires at least one team and accepts each team once per person.

The `secretary` team is labeled **دبیر رویداد**. Other team IDs are `technical`, `marketing`, `graphics`, `media`, `decoration`, `executive`, and `site`.

Portraits use Django's default storage, which is already configured for S3, under `staff/`. The public roster returns the storage URL. The deployed bucket needs to serve the portraits publicly because its URLs are unsigned. The frontend displays its placeholder for an entry without a portrait.

## Import the existing roster

From the frontend checkout, export the roster as UTF-8 JSON with Node.js 22.18+.

```bash
node --input-type=module -e 'import { staffTeams } from "./src/features/staff/data.ts"; console.log(JSON.stringify(staffTeams))' > /tmp/acpc-staff-roster.json
```

Run the import from the backend's `mono/` directory with the deployed environment or another environment whose database and storage you intend to populate. The frontend `public/` directory must be available on the same machine.

```bash
python manage.py import_staff_roster /tmp/acpc-staff-roster.json \
  --public-dir /path/to/ACPC-2026/public
```

The import combines team rows by name, validates portraits, and uploads them through the configured storage. It skips existing names so a retry preserves edits made in the admin. After the initial import, manage the roster in the admin.

## Public API

`GET /api/staff/` returns an unpaginated array of people with at least one team. The response includes `id`, `name`, `image` (the storage URL or `null`), `quote` (an empty string when unset), and `memberships`. Each membership has a `team` ID and `role` (`member` or `lead`). Writes are handled by Django admin.

Next.js uses its existing `/api` rewrite. Set `BACKEND_API_ORIGIN=http://localhost:8000` in the frontend environment to point the rewrite at a local backend, then restart Next.js. The first successful API response is authoritative, including an empty roster. The frontend uses its bundled roster when the endpoint returns 404 so it can also run against a backend that predates this endpoint.
