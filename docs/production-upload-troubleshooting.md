# Diagnose production upload HTTP 500

## Findings from this repository

The upload path is synchronous:

```text
Browser -> Traefik -> Django UploadView -> default_storage.save -> S3 bucket
```

`POST /api/upload/` requires a JWT access token and multipart form data containing
the binary file under `file`. It returns `201 {"url": "..."}` on success.
`xhr` in browser developer tools describes the request mechanism; it is not an
error or an upload format.

`mono/acm/views_uploads.py` calls `s3_save_and_get_url` directly. Neither that
view nor `mono/acm/storage_utils.py` queues a Celery task. The unhealthy worker
does not explain an upload failure through this code path.

The likely failure is S3 configuration, permissions, or network access. This is
a hypothesis until the checks below produce the actual exception. Database APIs
can work and `/healthz` can be healthy while storage is completely unavailable:
the health endpoint does not check storage.

One confirmed diagnostic issue: `mono/acm/exceptions.py` converts unexpected
exceptions to a generic 500 without logging their traceback. Therefore backend
logs may contain a 500 without the useful S3 error. Do not enable production
`DEBUG`; use the direct probe below instead.

These findings describe the local repository. Your running backend image is
`pourito/acpc-backend:d83d242400a6f0a5f4fc22917a6d12f94a40cd4b`.
Verify the deployed source before assuming it matches this checkout.

## 1. Reproduce and inspect the web container

On the production host, start logs, then retry one small photo upload:

```bash
docker logs --since 10m --tail 200 -f acpc-backend
```

Check the browser Network panel for the exact URL, HTTP method, status, response
body, and duration. The URL should end in `/api/upload/`, including the slash.
A JSON response containing `Internal server error` is consistent with this
project's exception handler. An HTML proxy response or a long timeout warrants
checking proxy/backend logs too.

To compare deployed code with the repository:

```bash
docker inspect --format '{{.Config.Image}}' acpc-backend
docker exec acpc-backend sed -n '1,180p' /app/mono/acm/views_uploads.py
docker exec acpc-backend sed -n '1,180p' /app/mono/acm/storage_utils.py
```

Do not paste a complete environment dump or unredacted credentials into a ticket.

## 2. Check effective Django storage settings

Run this on the production host. It reads effective settings inside the web
container and reports only whether values are missing or placeholders:

```bash
docker exec -i acpc-backend python - <<'PY'
import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'acm.settings')
import django
django.setup()
from django.conf import settings

for name in (
    'AWS_S3_ENDPOINT_URL',
    'AWS_STORAGE_BUCKET_NAME',
    'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY',
):
    value = getattr(settings, name, None)
    invalid = not value or str(value).endswith('_DEFAULT')
    print(name, 'MISSING/PLACEHOLDER' if invalid else 'SET')
print('Storage backend:', settings.STORAGES['default']['BACKEND'])
print('Region:', settings.AWS_S3_REGION_NAME)
print('Signed URLs:', settings.AWS_QUERYSTRING_AUTH)
PY
```

The backend environment must supply these exact names:

```dotenv
AWS_S3_ENDPOINT_URL=https://YOUR-PROVIDER-S3-ENDPOINT
AWS_STORAGE_BUCKET_NAME=YOUR-BUCKET-NAME
AWS_ACCESS_KEY_ID=YOUR-ACCESS-KEY
AWS_SECRET_ACCESS_KEY=YOUR-SECRET-KEY
```

Use the S3 API endpoint specified by your storage provider, including `https://`,
and a separate bucket name. Do not substitute a dashboard URL or public asset
URL. Settings silently fall back to `BUCKET_*_DEFAULT` when these variables are
missing. `LIARA_*` names are internal Python aliases, not environment names read
by this settings file.

The current code hardcodes `AWS_S3_REGION_NAME = 'us-east-1'`. Setting a different
region only in the container environment will not override that assignment. If
the provider requires another signing region, update Django settings to read
the environment variable and redeploy. Likewise, additional django-storages
options must actually be wired into Django settings; arbitrary environment
variables do not automatically become Django settings.

A Compose `.env` file supports Compose variable substitution; its existence
alone does not inject every value into a container. Ensure the backend service
uses `env_file` or explicit `environment` entries. This project also reads
`/app/mono/.env` if present, so checking effective Django settings is preferable
to checking only host files.

## 3. Get the actual storage exception

The following probe bypasses the API exception handler and exercises the same
upload helper from the same container. It creates **one small diagnostic text
object** in `user_uploads/YYYY/MM/DD/` on success and prints its key and URL.
Remove that specific diagnostic object through your storage dashboard after
testing. There is no automatic deletion.

```bash
docker exec -i acpc-backend python - <<'PY'
import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'acm.settings')
import django
django.setup()
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from acm.storage_utils import s3_save_and_get_url

result = s3_save_and_get_url(
    SimpleUploadedFile(
        'upload-diagnostic.txt',
        b'Production upload diagnostic\n',
        content_type='text/plain',
    ),
    folder=getattr(settings, 'UPLOADS_DEFAULT_FOLDER', 'user_uploads'),
)
print('Created key:', result.key)
print('URL:', result.url)
PY
```

This uses a fresh Django process with the deployed configuration. It tests the
storage path without depending on frontend formatting, authentication, or
Traefik. It does not test photo-specific size/metadata differences.

| Error/result | Action |
| --- | --- |
| Placeholder or invalid endpoint | Fix the endpoint/bucket environment passed to the backend. |
| `InvalidAccessKeyId`, `SignatureDoesNotMatch`, or credential errors | Verify the key pair, provider endpoint, signing region, and server clock. |
| `AccessDenied` during upload | Grant this credential object-write permission for the actual `user_uploads/` prefix in the selected bucket; check explicit policy denials. Public-read permission alone does not permit writes. |
| `NoSuchBucket` | Fix the bucket name or endpoint/account mismatch. |
| Endpoint connection, DNS, or connection timeout error | Check DNS and outbound HTTPS from the backend container/network to the provider. Host connectivity alone is insufficient. |
| TLS verification error | Correct endpoint/certificate trust. Keep TLS verification enabled. |
| Redirect or region error | Use the provider's API endpoint and required signing region. Configure addressing/signature options only if the provider requires them. |
| `PermissionError`, temporary-file error, or no space | Check writable temporary storage and container/host disk space, especially if small uploads work but larger photos fail. |
| Probe succeeds but HTTP upload fails | Verify the deployed HTTP request, token, file field, file size, web-process configuration, and proxy routing. Compare small and failing photos and inspect the web logs. |

If the storage probe fails, fix that error first. Restarting Celery will not fix
the failing storage call.

## 4. Verify the frontend request

```ts
const form = new FormData();
form.append('file', selectedFile); // A browser File, not a filename or base64 string.

const response = await fetch('/api/upload/', {
  method: 'POST',
  headers: { Authorization: `Bearer ${accessToken}` },
  body: form,
});
if (!response.ok) throw new Error(`Upload failed: ${response.status}`);
const { url } = await response.json();
```

Let the browser set `Content-Type` and the multipart boundary. Remove any shared
client default that forces JSON for this request. Use the actual API origin if
the frontend does not proxy `/api/` to Django. The existing default DRF parsers
support multipart; an explicit parser change is not established as the fix.
See the [DRF parser documentation](https://www.django-rest-framework.org/api-guide/parsers/).

For this implementation, missing `file` normally returns 400, invalid/missing
authentication normally returns 401, and unsupported content types can return
415. A storage exception can return 500. A malformed request is still worth
checking, but `xhr` itself is not the cause.

If POST succeeds with 201 but loading the returned URL gives 403, that is a
separate read-access problem. `AWS_QUERYSTRING_AUTH = False` produces unsigned
URLs; it does **not** make the object public. For intentionally public photos,
configure appropriate public read access for the intended prefix. For private
uploads, use an authenticated or signed-URL design instead of making the whole
bucket public. Review [django-storages S3 settings](https://django-storages.readthedocs.io/en/stable/backends/amazon-S3.html).

## 5. Apply the configuration fix

Update the backend service's real environment source in the deployment stack.
The repository workflow uses `/srv/stack` and the Compose service name `backend`.
After correcting the environment, recreate that service:

```bash
cd /srv/stack
docker compose up -d --no-deps --force-recreate backend
```

An ordinary `docker restart` does not inject updated Compose environment values.
If a Python settings change was needed, build/deploy the corrected image through
the existing deployment pipeline as well. Retry the storage probe, then upload
a real photo from the frontend and confirm both HTTP 201 and a loadable URL.

## 6. Diagnose Celery health independently

The shared Dockerfile probes `http://localhost:8000/healthz`. A container that
starts only `celery -A acm worker ...` normally has no HTTP server on port 8000.
If Compose has not overridden the inherited healthcheck, this can mark a working
worker unhealthy. Confirm that hypothesis on the production host:

```bash
docker inspect --format '{{json .Config.Healthcheck}}' celery_worker
docker inspect --format '{{json .State.Health}}' celery_worker
docker logs --since 10m --tail 100 celery_worker
docker exec celery_worker celery -A acm inspect ping --timeout=5
```

A ping response proves a worker is responding through the broker; with multiple
workers, check that the response identifies the intended worker. Inspect logs
for Redis/broker connection failures if there is no response. Also check that
the configured broker uses the reachable Redis service rather than the default
`127.0.0.1` when Redis runs in another container.

If the failure is the inherited HTTP probe, override the worker service's
healthcheck in Compose. For a single-worker setup, for example:

```yaml
healthcheck:
  test: ["CMD", "celery", "-A", "acm", "inspect", "ping", "--timeout=5"]
  interval: 60s
  timeout: 10s
  retries: 3
  start_period: 30s
```

Use the actual Compose worker service name when recreating it. The container
name `celery_worker` is not necessarily the Compose service name. Docker's
[healthcheck reference](https://docs.docker.com/reference/dockerfile/#healthcheck)
explains how the probe determines health status.

## If the cause is still unclear

Collect the sanitized storage-probe traceback, upload HTTP status/body/duration,
and worker healthcheck output. Those identify the next fix much more reliably
than container status alone. A future backend observability improvement is to
log unexpected exceptions with `logger.exception(...)` inside the exception
handler before returning the generic 500. Keep exception details out of public
API responses. This guide does not change runtime code or production services.
