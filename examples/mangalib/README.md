# mangalib examples

Examples for [`mangalib-python-sdk`](../../packages/mangalib/) (`import mangalib`). For
ranobelib.me see [`../ranobelib/`](../ranobelib/).

Every script in this directory is a complete, self-contained program — save/copy it as-is
and run `python examples/mangalib/<file>.py`. Each one was actually executed against the
live mangalib.me site to produce the "Expected output" comment at the bottom of the file.
Titles/chapters may change or get removed on the site over time, so an old "Expected output"
block can drift from what you see when you re-run a script — that's the site changing, not a
bug in the SDK.

`MangaLib` has the same title/chapter/translation methods as `RanobeLib`; what differs is the
chapter itself (a list of page images instead of text), closed chapters, and the export
formats. The scripts below show the mangalib side of each feature, so they don't assume
you've read the ranobelib ones.

| File | Feature |
|---|---|
| [`01_title_metadata.py`](01_title_metadata.py) | `get_info()` — title metadata, the type of work in `country`, `Title.base_names` |
| [`02_table_of_contents.py`](02_table_of_contents.py) | `get_table_of_contents()` — volumes/chapters without pages |
| [`03_single_chapter.py`](03_single_chapter.py) | `get_chapter()` — one chapter's pages |
| [`04_multiple_chapters.py`](04_multiple_chapters.py) | `get_chapters()` — several chapters at once, in the requested order |
| [`05_volumes.py`](05_volumes.py) | `get_volume()` / `get_volumes()` |
| [`06_translations.py`](06_translations.py) | `get_translations()`, `branch_id`, `MultipleTranslationsError`; closed chapters: `RestrictedView`, `AuthRequiredError` |
| [`07_download_title.py`](07_download_title.py) | `download_title()` — the whole title; `branch_id` / `translation_index`, closed chapters skipped, `on_chapter`, `verbosity` |
| [`08_page_images.py`](08_page_images.py) | `list_image_servers()`, `page_url()`, `download_page()` / `download_pages()`, server fallback, `PageDownloadError` |
| [`09_export_formats.py`](09_export_formats.py) | `export()` to CBZ/PDF — a chapter, a volume, a mix, a whole title; ComicInfo.xml, the `pdf` extra |
| [`10_sizing.py`](10_sizing.py) | `chapter_size()` / `volume_size()` / `estimate_title_size()` — exact sizes from HEAD requests, no image traffic |
| [`11_custom_exporter.py`](11_custom_exporter.py) | your own export format: `Exporter`, `register()`, `EXPORTERS`, `fetch_pages` |
| [`12_catalog_listing.py`](12_catalog_listing.py) | `Catalog` — `list_titles()` filters (AND/OR), `list_genres()` / `list_countries()` (title types) / `list_statuses()`, pagination, a listed title in `MangaLib`, `refresh=True` |
| [`13_disk_caching.py`](13_disk_caching.py) | disk cache: `cache_dir`, `cache_ttl`, `refresh=True`, hits/misses via `verbosity="full"`, `cache_stats()` / `CacheStats` / `clear_cache()`; what isn't cached (page images, closed chapters) |
| [`14_error_handling.py`](14_error_handling.py) | `MangaLibError` and its subclasses, each reproduced live except `RateLimitError`; `AccessBlockedError` and `headers=` |
| [`15_related_titles.py`](15_related_titles.py) | `get_relations()` — sequel, colored version, novel spin-off, anime: `Relation`, `RelatedMedia` (`site_id`, `kind`, `type`); `Catalog.list_relation_types()`; opening the ones on mangalib.me with `MangaLib` |
| [`16_proxy_pool.py`](16_proxy_pool.py) | `ProxyPool`, `Priority`, `ProxySlotSnapshot` — multi-IP egress for `MangaLib` & `Catalog`, concurrent `download_title()`, multi-proxy `ImageFetcher`, and pipelined `export()` |

See the [full API reference](https://LLIJIYAPNIK.github.io/libsocial-sdk/mangalib-reference/)
for every public class/method.
