# 22/7 Spider

## About

A spider to get all the articles and images from 22/7 members' blogs and convert them into markdown files that can be used in hexo.

Preview of markdown files in [22/7 WiKi blog](https://github.com/227WiKi/blog)

**All the markdown files can be found in this repo, check them by searching in the folders, most of the file names are renamed by md5, please check the file name at the link suffix on the [22/7 WiKi blog](https://github.com/227WiKi/blog)**

Updated from [227-blog-generator](https://github.com/zzzhxxx/227-blog-generator)

## Updates

- [x] 天城サリー
- [x] 河瀬詩
- [x] 宮瀬玲奈
- [x] 西條和
- [x] 白沢かなえ
- [x] 涼花萌
- [x] 雨夜音
- [x] 清井美那
- [x] 麻丘真央
- [x] 望月りの
- [x] 相川奈央
- [x] 椎名桜月
- [x] 四条月
- [x] 月城咲舞
- [x] 折本美玲
- [x] 北原実咲
- [x] 黒崎ありす
- [x] 橘茉奈
- [x] 桧山依子
- [x] 三雲遥加
- [x] 南伊織
- [x] 吉沢珠璃

## Require

- Python >= 3.8
- requests
- BeautifulSoup
- tqdm
- python-dotenv
- google-genai (translation only)

## Usage

### Install requirements

```
pip install -r requirements.txt
```

### Configure Backblaze B2 (or legacy Cloudflare R2)

The scraper supports Backblaze B2 via its S3-compatible API (preferred when
`B2_*` is configured) and retains Cloudflare R2 as a backward-compatible
fallback.

For Backblaze B2, create an Application Key with Read & Write access to the
blog media bucket (`227wiki-blog` in `us-east-005`). The scraper uploads
objects at `<author>/<filename>` (empty prefix by default) with
`Cache-Control: public, max-age=31536000, immutable` and writes public URLs
below `https://blog-res.227wiki.eu.org` (fronted by Cloudflare Proxy +
Transform Rule rewriting `/<path>` to `/file/227wiki-blog/<path>`).

#### Sample .env (Backblaze B2)

```
B2_ENDPOINT=https://s3.us-east-005.backblazeb2.com
B2_BUCKET_NAME=227wiki-blog
B2_ACCESS_KEY_ID=xxxxxxxxxxxxxxxxxxxxxxxxx
B2_SECRET_ACCESS_KEY=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# Optional overrides (B2_REGION is inferred from B2_ENDPOINT when omitted)
B2_PREFIX=
BLOG_RESOURCE_BASE_URL=https://blog-res.227wiki.eu.org
# B2_REGION=us-east-005
# BLOG_UPLOAD_CACHE_CONTROL=public, max-age=31536000, immutable
```

#### Sample .env (Cloudflare R2 fallback)

If no `B2_*` variables are configured (or `STORAGE_BACKEND=r2` is set), the
client falls back to Cloudflare R2 (`archive/blog/<author>/<filename>`):

```
R2_ACCOUNT_ID=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
R2_ACCESS_KEY_ID=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
R2_SECRET_ACCESS_KEY=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
R2_BUCKET_NAME=archive

# Optional overrides
BLOG_RESOURCE_BASE_URL=https://res.227wiki.eu.org/archive/blog
R2_BLOG_PREFIX=archive/blog
# R2_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
# R2_REGION=auto
```

`BLOG_RESOURCE_BASE_URL` is the single public URL setting. `B2_PREFIX` (or
`R2_BLOG_PREFIX` for R2) is the object-key prefix inside the configured bucket;
it is not included twice by the URL builder.

### Test URL mapping and storage signing

```
python -m unittest discover -s tests
```

To validate the configured credentials and bucket without uploading, deleting,
or changing any object, run:

```
python validate_r2.py
```

GitHub Actions also provides a read-only `Validate R2 Migration` workflow
(`.github/workflows/validate-r2.yml`) that runs the unit tests and the same
bucket check via `workflow_dispatch` without running the scraper or pushing
generated posts.

### Get blogs

```
python main.py
```

### Migrate R2 URLs to Backblaze B2

Use `migrate_r2_to_b2_urls.py` to rewrite recognized Cloudflare R2 blog URLs
(`https://res.227wiki.eu.org/archive/blog/<author>/<filename>`) to the new B2
public domain (`https://blog-res.227wiki.eu.org/<author>/<filename>`). The
command is a dry-run unless `--write` is supplied; it preserves query strings,
fragments, and percent-encoding, skips `.git`, `node_modules`, and `.venv`,
reports unrecognized URLs without changing them, and never touches legacy AList
URLs.

```
python migrate_r2_to_b2_urls.py . ../blog/source/_posts \
  ../blog/_config.Acrylic.yml ../blog/_config.anzhiyu.yml \
  ../227wiki-astro/src/content/blog

python migrate_r2_to_b2_urls.py --write . ../blog/source/_posts \
  ../blog/_config.Acrylic.yml ../blog/_config.anzhiyu.yml \
  ../227wiki-astro/src/content/blog
```

Use `--old-base-url`, `--new-base-url`, and `--show-all` to override defaults
or display every unique mapping.

### Migrate legacy AList URLs

The migration command is a dry-run unless `--write` is supplied. It only maps
recognized `/d/Backup/Blog/<author>/<filename>` URLs and reports malformed
legacy values without changing them.

```
python migrate_legacy_blog_urls.py . ../blog/source/_posts \
  ../blog/_config.Acrylic.yml ../blog/_config.anzhiyu.yml

python migrate_legacy_blog_urls.py --write . ../blog/source/_posts \
  ../blog/_config.Acrylic.yml ../blog/_config.anzhiyu.yml
```

## Production pipeline

The `Daily Update` workflow (`.github/workflows/actions.yml`) is the only place
where posts are scraped, translated and distributed. It runs every 12 hours and
on manual dispatch, one run at a time.

| Repository | Role |
| --- | --- |
| `227WiKi/blog_spider` | Scrapes, uploads media to Backblaze B2 (or R2 fallback), stores untranslated originals by member |
| `227WiKi/blog` (`source/_posts/`) | Authoritative Markdown, builds the Hexo site |
| `227WiKi/227wiki-astro` (`src/content/blog/`) | Byte-identical mirror, builds the Wiki |

Each run:

1. runs the unit tests, then scrapes new posts and uploads their media to Backblaze B2 (or R2 fallback);
2. checks out both target repositories;
3. adds the scraped originals to the blog repository, then commits their
   untranslated backups to `blog_spider/<member_id>/<post_id>.md` alongside
   the scrape progress (`latest`);
4. mirrors the blog repository to the Astro repository;
5. translates every untranslated post found in the blog repository;
6. pushes the translated Markdown to the blog repository, then makes the final push
   to `227WiKi/227wiki-astro` under `src/content/blog/`;
7. verifies that both repositories hold identical posts.

### Commands

```
python translate.py --posts-dir <blog checkout>/source/_posts
python distribute.py merge-originals --source blog_output --repo <blog checkout> --posts-path source/_posts --branch master
python distribute.py backup-originals --source blog_output --backup-root .
python distribute.py push-translations --repo <blog checkout> --posts-path source/_posts --branch master
python distribute.py mirror --source-repo <blog checkout> --source-path source/_posts --source-branch master \
  --repo <astro checkout> --posts-path src/content/blog --branch <branch>
python distribute.py verify --source-repo <blog checkout> --source-path source/_posts --source-branch master \
  --repo <astro checkout> --posts-path src/content/blog --branch <branch>
python distribute.py mirror-dir --source <posts directory> --target <posts directory>
```

The Git commands reset the given checkouts to their remote branch. They refuse
to run on a checkout with uncommitted changes or unpushed commits, so use
dedicated clones rather than a working copy. `mirror-dir` only copies files.

`translate.py` skips posts whose frontmatter has `translated: true` and posts
without any text or image, so neither triggers an API request. A post whose
translation failed is left unchanged and is picked up by the next run, whether
or not that run scraped anything.

### Consistency and recovery

The repositories are updated in separate pushes. The workflow uses the upstream
blog as the source of truth for mirror reconciliation:

- The blog repository is always pushed first, and the mirror only copies what
  is already on its remote branch. The mirror can lag behind but never lead.
- `mirror` compares the complete post directories on every run. It adds missing
  posts, updates stale ones and so repairs anything an earlier run failed to
  push, without scraping or translating again.
- A file is never replaced by a less complete version of itself: a translated
  post is not overwritten by an untranslated one, and a post with a body is not
  overwritten by an empty one. Such a file is reported and left alone.
- Nothing is force-pushed. When a branch moved, the push is rejected; the
  script fetches the new head, applies its change again on top of it and
  retries up to four times. A translation is only applied when the remote file
  still equals the version that was translated.
- No commit is created when nothing changed.
- Posts deleted from the blog repository are removed from the mirror, but a run
  aborts the mirror instead of deleting more than `MIRROR_MAX_DELETIONS` (5)
  posts. Scraped output never deletes anything.
- A failed step does not stop the later ones. The last step lists every outcome
  and fails the run, and the next run retries from the repository state.

If every push attempt for a batch of translations fails, those translations are
lost with the runner and requested again by the next run.

### Secrets and variables

Configure these in the `227WiKi/blog_spider` repository settings.

| Name | Kind | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | secret | Translation. Only this repository needs it. |
| `API_TOKEN_GITHUB` | secret | Checkout and push for both target repositories. Needs `contents: write` on `227WiKi/blog` and `227WiKi/227wiki-astro`. |
| `ASTRO_BLOG_BRANCH` | optional variable | Branch of `227WiKi/227wiki-astro` that receives the mirror. Defaults to `main`. |
| `GEMINI_MODEL` | optional variable | Gemini model ID. Defaults to `gemini-4-hydrogen`. |
| `B2_BUCKET_NAME`, `B2_ACCESS_KEY_ID`, `B2_SECRET_ACCESS_KEY` | secrets | Backblaze B2 media upload (preferred once configured). |
| `B2_ENDPOINT` | optional variable | Backblaze B2 S3 endpoint. Defaults to `https://s3.us-east-005.backblazeb2.com` when B2 secrets are set. |
| `B2_REGION` | optional variable | Backblaze B2 signing region. Inferred from `B2_ENDPOINT` (e.g. `us-east-005`) when omitted. |
| `B2_PREFIX` | optional variable | Object-key prefix inside the B2 bucket. Defaults to `""`. |
| `BLOG_RESOURCE_BASE_URL` | optional variable | Public blog media base URL. Defaults to `https://blog-res.227wiki.eu.org` when B2 is configured (or `https://res.227wiki.eu.org/archive/blog` on R2 fallback). |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME` | secrets (legacy fallback) | Cloudflare R2 media upload fallback until B2 secrets are configured. |
| `R2_ENDPOINT`, `R2_REGION`, `R2_BLOG_PREFIX` | optional variables (legacy fallback) | Optional R2 endpoint, region (`auto`), and prefix (`archive/blog`) overrides. |

A token without access to the Astro repository only fails the Astro steps;
scraping, translation and the blog repository keep working, and the mirror is
repaired by the first run after the access is fixed. Without write access to
the blog repository no translation is requested.

# License

GPL V3.0


## Article contract, translation and image maintenance

The scraper validates every new Markdown file before writing it to the flat
`blog_output/` directory. It keeps the existing MD5 formula and uses canonical
Japanese member names. Titles and descriptions are serialized as YAML strings.
If a scrape is incomplete, its valid output remains in `blog_output/` and `latest`
stays at the previous successful position. The scrape command exits nonzero. The
current Actions workflow only merges output from a successful scrape step.

Translation defaults to Gemini 4 Hydrogen (`gemini-4-hydrogen`) through the
Google Gen AI SDK and uses `GEMINI_API_KEY`. The translation instructions live
in [`prompts/translate_ja_zh.md`](prompts/translate_ja_zh.md). Its `{{MEMBER_NAMES}}`
line is replaced with the member names from `members.py`, so new members and
name changes only need to be added there. To use a different
model or prompt, set `GEMINI_MODEL` or `TRANSLATION_PROMPT_FILE`, or use `--model`
and `--prompt-file`. The `--dry-run` option inspects source files without calling
Gemini or rewriting posts. Translated articles retain their original source body
and include the same R2 images directly in both languages. New model-generated
translations record the requested model ID in frontmatter, for example
`translation_model: "gemini-4-hydrogen"`. The field is optional for existing
translations and absent when an image-only post skips the model.

```sh
python post_contract.py --posts-dir blog_output --require-untranslated
python post_contract.py --files path/to/article.md --require-translated
python translate.py --posts-dir path/to/posts --dry-run
```

The scraper uses Pillow to verify and decode image data before uploading it. The
R2 client checks the upload checksum and uses the configured bucket, public URL
base and object-key prefix. A failed download or upload blocks that article.

### Check image health

Run `image_health.py` manually from a local checkout when you want to inspect
images. The `Daily Update` GitHub Actions workflow does not invoke it.

```sh
python image_health.py --posts-dir path/to/posts --output image-health.json
python image_health.py --posts-dir ../227wiki-astro/src/content/blog --status active --output active-health.json
python image_health.py --files path/to/article.md --no-r2 --output public-health.json
python image_health.py --posts-dir path/to/posts --member mao --date-from 2026-01-01 \
  --verify-r2-bytes --output member-health.json
```

Health checks read covers and HTML or Markdown images, aggregate references by
resource, and report the public and R2 results separately. Use `--post-ids`,
`--date-to` or `--limit` to narrow a scan. `--status active` selects current
members and `--status graduated` selects former members from the local member
registry. R2 reads require the same environment variables as the scraper. `--no-r2` checks public resources only. Exit code 2
means the report contains unhealthy or unverified resources. Exit code 1 indicates
an input, read or configuration error. `--exit-zero` changes exit code 2 to 0.

### Preview or execute a repair

Run `image_repair.py` manually from a local checkout. Review its preview before
using `--execute`. The `Daily Update` GitHub Actions workflow does not invoke it.

```sh
python image_repair.py --report image-health.json --output repair-preview.json
python image_repair.py --report image-health.json --execute --max-repairs 3 \
  --output repair-results.json
```

The default preview matches candidate images against the relevant official
article and validates the remote bytes. Use `--posts-dir` with `--post-ids` or
`--urls` to start with a targeted health check. Execution rechecks R2 immediately
before every conditional write. A write can only create a missing key or replace
the exact damaged version that was read. An unresolved source or a concurrent
change leaves the key alone. After upload, the command rechecks storage and the
public URL. If R2 has recovered and the public URL is still unhealthy, run the
health check again after the CDN has refreshed. Markdown and public URLs remain
as they were before the repair.

Python 3.9 or newer is supported by the local image tools. The requirements now
include PyYAML and Pillow. The published workflow's Python versions are used by
its existing jobs.
