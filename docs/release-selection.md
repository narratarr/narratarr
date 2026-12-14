# Choosing a release

**Pick a release**, **Pick another**, and **Other releases** share the same picker.
Use its File format and Source controls to narrow the current search. Sort by
Recommended, title match, seeders, file size or bitrate. Size and bitrate offer
both directions; unknown or invalid numeric values sort last. Reset restores the
complete list and its recommended order. Lists over 50 matches have Previous/Next
pages; filtering and sorting always run over all results before paging. These controls
apply to this search only and do not change global preferences or automatic picks.
Ebook searches offer ebook formats instead of audio formats.

**Recommended** is an order for manual inspection, separate from automatic
selection. Each row gives a short reason. Usable choices in your languages with
reported availability come first; fresh plausible matches precede previously
failed or turned-down choices. Explicit recording conflicts remain lower. Retry
options stay visible, and choosing a numeric sort gives that literal order.

A requested narrator's full name can be an inspection lead without being an
explicit narrator credit. Such a lead needs matching title evidence and no
explicit recording conflict. An explicit `Chaptered` layout tag can be accounted
for in the manual order while the original title score and automatic-review
requirement remain unchanged. Unexplained publisher, subtitle and commentary
words are not treated as metadata just because they follow a year. Unsupported
leads can therefore remain lower in the list. Name mentions never establish the
recording's contents or override automatic safeguards.

A **Title match** score combines title/author similarity and series-number checks.
It is not a probability or recording verification. A requested title appearing
inside a longer name does not establish the same work: unresolved differences
stay below the automatic-selection threshold and remain available manually.
Primary-title similarity can retain a manual candidate whose subtitle differs;
that retrieval fallback never establishes complete work identity.
Canonical subtitles and bracketed title words are preserved; only recognized
edition or catalog-known series qualifiers can be removed. Unicode names are
preserved, and explicit book numbers are distinct from chapter/file numbers.

Release-name indicators
call out adaptations, full cast, abridgement, collections, sequels and partial
content, including explicitly labelled summaries. A summary cannot substitute for
the full book in either ebook or audiobook searches. Explicitly different recording details rank below otherwise comparable
candidates and automatic search leaves them for a person to select. An adaptation
or collection explicitly named in the requested title can still be selected
automatically. Explicit narrator names are compared when both sides provide them.
**Source lists narrator** identifies a structured source field; **Name credits
narrator** identifies a credit parsed from listing text. **Release-name hints**
are interpretations of that text. None establishes a file's actual contents.
Missing narrator or edition information remains unknown and carries no penalty.
Unknown extra title text, unverified credit-list members, uploader labels and
unsupported subtitle aliases can still need manual review. This intentionally
trades some automatic matches for avoiding a different work; uncertainty alone
does not remove a row. Recognized coauthors use catalog-known identities rather
than assuming arbitrary alphabetic words are names.
When the request names a Special Edition or narrator, matching explicit evidence
is preferred over unknown evidence. A Special Edition label alone does not prove
the narrator. Author names alone never establish self-narration.

These are conservative hints from listing metadata, not an inspection of the
media. Archive and PAR2 filenames can be normal Usenet subjects, so those labels
alone do not block automatic selection. Technical sample rate does not mean
partial content. Explicit drama and missing-part wording provide review hints.
Disc numbers warn that completeness is
unknown; a numbered subject such as `7of8.mp3` is likewise a warning, not proof
of a partial download. Ebook names listing conflicting EPUB/AZW3 formats receive
an informational indicator; the source-reported format is retained. Original release names remain visible and wrap rather than being cut off.

**Same torrent** marks matching valid torrent info hashes (including hex/base32
magnet hashes). It establishes a shared payload, not a verified narrator or edition.
**Possible duplicate** is weaker: a strong title match or identical normalized
subject, together with the same known format, protocol and displayed file size.
A rounded size cannot prove identical content.
Overlapping size and hash evidence is kept visible on every related row.
The group number links matching rows; every source keeps its own Grab button,
client routing, failed-release and turned-down status. Nothing is merged or removed.

The full result set already returned by the sources is available for local
filtering, including results after the former 60-row cutoff. No extra source
requests, detail scraping, downloads, migrations or new dependencies are needed.


Large searches yield to other API tasks during matching, return only the picker’s
listing fields, and render at most 50 release rows per page. They make no per-row
source request. The response still contains all matching listings, so response size
and in-memory sorting grow with result count. These safeguards do not establish
actual recording contents or guarantee performance for every indexer response.

## Related matching designs

[AIOStreams' pipeline and matching options](https://github.com/Viren070/AIOStreams/blob/d5becebe9d7f299404f69c99243f4a8c70d422c2/packages/docs/content/docs/configuration/options.mdx)
separate parsing, metadata matching, filtering, deduplication, sorting, limits and
formatting. Exact title mode compares complete parsed titles; contains mode uses
partial similarity. Required filters handle Unknown explicitly; preferred
attributes affect ranking. This separation informs the picker, while its
movie/TV parser and year/season assumptions are not used as book identity rules.

AIOStreams can connect duplicates through filename, hash plus file identity,
NZB URL and optional attribute/size fingerprints, then choose source/service
winners. Audiobook edition uncertainty makes that too strong here: stronger hash
and weaker subject/size evidence annotate rows, and every source stays available.

[Readarr's parser](https://github.com/Readarr/Readarr/blob/develop/src/NzbDrone.Core/Parser/ParsingService.cs)
separates exact book/edition lookup from fuzzy fallback.
[beets](https://docs.beets.io/en/latest/reference/config.html#autotagger-matching-options)
and [Picard](https://picard-docs.musicbrainz.org/en/latest/config/options_matching.html)
separate similarity from automatic acceptance. These are design references, not
an edition-verification service. No new model, fingerprinting or per-row catalog
lookup is introduced.
