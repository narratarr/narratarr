# Choosing a release

**Pick a release**, **Pick another**, and **Other releases** share the same picker.
Use its File format and Source controls to narrow the current search. Sort by
Recommended, title match, seeders, file size or bitrate. Size and bitrate offer
both directions; unknown or invalid numeric values sort last. Reset restores the
complete list and its recommended order. Lists over 50 matches have Previous/Next
pages; filtering and sorting always run over all results before paging. These controls
apply to this search only and do not change global preferences or automatic picks.
Ebook searches offer ebook formats instead of audio formats.

A **Title match** percentage measures the existing title/author and series-number
checks. It does not verify a narrator or recording. Release-name indicators now
call out adaptations, full cast, abridgement, collections, sequels and partial
content, including explicitly labelled summaries. A summary cannot substitute for
the full book in either ebook or audiobook searches. Explicitly different recording details rank below otherwise comparable
candidates and automatic search leaves them for a person to select. An adaptation
or collection explicitly named in the requested title can still be selected
automatically. Explicit narrator names are compared when both sides provide them.
Missing narrator or edition information remains unknown and carries no penalty.
When the request names a Special Edition or narrator, matching explicit evidence
is preferred over unknown evidence. A Special Edition label alone does not prove
the narrator. Author names alone never establish self-narration.

These are conservative hints from listing metadata, not an inspection of the
media. Archive and PAR2 filenames can be normal Usenet subjects, so those labels
alone do not block automatic selection. Disc numbers warn that completeness is
unknown; a numbered subject such as `7of8.mp3` is likewise a warning, not proof
of a partial download. Ebook names listing conflicting EPUB/AZW3 formats receive
an informational indicator; the source-reported format is retained. Original release names remain visible and wrap rather than being cut off.

**Same torrent** marks matching valid torrent info hashes (including hex/base32
magnet hashes). It establishes a shared payload, not a verified narrator or edition.
**Possible duplicate** is weaker: a strong title match, the same known format,
protocol and displayed file size. A rounded size cannot prove identical content.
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
