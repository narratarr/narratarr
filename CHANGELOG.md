# Changelog

All notable changes to Narratarr. The app shows this under **Settings → Updates**.

## Unreleased

- **Manual recommendations explain the choice.** Useful recording-name leads can come earlier without qualifying for automatic selection. Fresh plausible choices precede failed or turned-down results, which remain available for retry. Each row explains its evidence and uncertainty; explicit numeric sorts keep their literal order.

- **Choose between recordings more easily.** The release picker has search-local format and source filters, numeric sorting, and a shown/total count. Title matches are labelled separately from recording evidence; adaptations, collections, abridgement and explicit narrator conflicts are left for manual review. Explicit Special Edition and narrator evidence are preferred, and labelled summaries are held for review. Shared torrent hashes and possible duplicates are marked without removing any source; overlapping evidence stays traceable. Original release names wrap, and filtering includes results beyond the former 60-row limit. Large lists use 50-row pages and matching yields to other requests; technical audio metadata is excluded from narrator/series inference.

## 0.9.10 — 2026-12-07

- **No more doubled books in Audiobookshelf.** A new download could show up in Audiobookshelf twice, once as a broken "missing" copy. Audiobookshelf's folder watcher spotted the book while its files were still arriving, and Narratarr's library rescan raced it over the same folder. Now a new book's folder is put together out of sight and appears whole in one step. When Audiobookshelf's watcher is on, Narratarr hands it the new book instead of rescanning the whole library. It only does that when it can tell where Audiobookshelf sees the book, from one they both already have. Otherwise it rescans as before. Reported on the Discord by aarsenca and The_Crimson_Chin.
- **Book 2 isn't book 1.** Picking a release ignored the number in a series, so "Dungeon Crawler Carl Book 2" could score 100% for book 1 and get grabbed. Now a different place in the series, or a missing number from the title ("Bookname 1" against "Bookname 2"), keeps a release below the automatic-pick line. When the book's place isn't known, anything past book 1 is left for you to pick. Reported on the Discord by The_Crimson_Chin.
- **The author in a search counts.** Searching "Cuckoo's Egg Clifford Stoll" ranked C. J. Cherryh's *Cuckoo's Egg* level with Stoll's book, because the title alone fit inside the search. Words beyond the title now have to match the author. Reported on the Discord by Fizzy.
- **Covers only come from the internet.** A cover's address comes from wherever the book was found, and on AudiobookBay that's whoever posted it. Narratarr fetched it without checking, so a crafted address could make it send requests to your router, NAS or other machines on your network. Covers are now fetched only from public internet addresses, every redirect is checked too, and only real pictures are kept. This covers downloads and Tidy.
- **See which download a book is.** Each download on Activity shows the release name under the author, so you can tell which upload was picked. Suggested on the Discord by The_Crimson_Chin.
- **Bitrate, chapters and files in a book's details.** A finished audiobook's details show its bitrate (averaged over the files, when there are several), its chapters with their start times, and its audio files. When a book has no chapter markers, each file counts as a chapter, and the details say so. Contributed by MagicLegend.
- **Discover says why M4B comes first elsewhere.** Next to the Format control on indexer results, a short note says automatic picking and Other releases prefer M4B. Discover itself keeps the indexer's order. Contributed by curator8888.

## 0.9.9 — 2026-12-07

- **Chapters play again in books split into parts.** Since 0.9.8, picking a chapter that starts a new file (common in books made of many MP3s) went to the right place but stayed paused. It plays now.
- **Security updates for two libraries.** soupsieve (used to read AudiobookBay pages) and opentelemetry-api are updated to versions that fix known slowdown bugs. Neither could be triggered in Narratarr as it runs today.

## 0.9.8 — 2026-11-27

- **Pick up where you left off on an iPhone.** Reopening a book in the built-in player on an iPhone could start it from the beginning, and save the beginning as your place. Safari there doesn't load a book until you press play, and the player took the still-loading file's 0:00 for where you were. Now it keeps your place until the audio gets there, and tries again if Safari ignores the jump. A book that already lost its place needs dragging back to it once.

## 0.9.7 — 2026-11-17

- **Your Hardcover shelf comes to Wanted.** Connect Hardcover under Settings → Search & sources, and books you mark **Want to Read** on hardcover.app are matched on Audible and added to Wanted, as an audiobook, an ebook or both. Narratarr checks every six hours, or when you press **Check now**. Connecting uses a short code you approve on Hardcover, so you never paste a password or key into Narratarr. It can only read your profile and shelves, and **Disconnect** signs it out on Hardcover too. Each shelf book is handled once, so one you take off Wanted stays off, and the panel shows what happened to each, including books Audible doesn't have. Those get another look each month, or straight away with **Look again**. Hardcover's API is still in beta. Asked for on the Discord by NOAH.

## 0.9.6 — 2026-11-17

- **Tidy one book.** A finished book has a **Tidy this book** button next to **Edit details**. Fix its details, press it, and Narratarr shows where the book will go (or why it can't move yet), then moves just that one. It uses the same checks as Tidy library, and Undo puts it back. Admins only. Suggested on the Discord by aarsenca.
- **Fill in missing details before filing a download.** Turn this on under Settings → General, and a download that finishes without a series, narrator or year is looked up on Audible before its folder is named, so a layout that uses them gets them. Only empty details are filled, only from a book whose title and author match, and if Audible can't be reached the book is filed as it is. Off by default. Suggested on the Discord by aarsenca.

## 0.9.5 — 2026-11-17

- **Torrents from Prowlarr start downloading.** Prowlarr gives most torrents an info hash, and Narratarr built the magnet from that hash alone, with no trackers. qBittorrent (or any client) then sat on **Downloading metadata** for hours while it hunted for peers, and on a private tracker it never started. Narratarr now fetches the indexer's own torrent or magnet, which has the trackers, and only falls back to the hash, saying so, if the indexer won't hand it over. The same goes for Torznab. Books grabbed before this update need their release picked again. Reported on the Discord by ook4mi.
- **Send uncached torrents to your own client.** If you use TorBox or Real-Debrid alongside qBittorrent, Transmission or Deluge, Settings → Downloads → **When your cloud service hasn't cached a torrent** can send a release the service doesn't have yet to your own client instead, where it downloads and keeps seeding. It only does this when the service definitely says it doesn't have it. If it can't answer, the release goes to the service as before, with the reason shown on the book. Off by default. TorBox's check is documented. Real-Debrid's is reported to be switched off, so only a "yes, cached" answer from it is trusted. Asked for on the Discord by NOAH, contributed by curator8888.
- **Audiobooks and ebooks in separate Audiobookshelf libraries.** A new `{kind}` in the folder layout files audiobooks under `Audiobooks/` and ebooks under `Ebooks/`, and there's a preset for it, **Audiobooks and ebooks apart**. Pick a second Audiobookshelf library for ebooks under Settings → Audiobookshelf, and it's rescanned after each ebook download. Tidy library moves existing books to match. Suggested on the Discord by Motr.
- **Fill in missing details asks Audiobookshelf first.** With Audiobookshelf connected, a book's missing series, narrators, year and ASIN come from your own Audiobookshelf library when it has the book, and Audible is only asked for the rest. As before, nothing a book already has is overwritten. Suggested on the Discord by aarsenca.
- **Tracker links stay on the server.** A release's indexer link and tracker list can carry a private tracker's passkey, and they were sent to the browser, where listeners could see them too. The page never used them, so they're no longer sent at all. A torrent's hash comes from the indexer, so it's now checked to be a real hash before it goes to a cloud service. Audiobookshelf library ids are checked the same way before they're used.

## 0.9.4 — 2026-11-06

- **A download that fails gets another release.** When the release itself is bad (your download client says the download failed, a debrid service says the torrent is dead, it finds no seeds in a week, or there's no audio in it), Narratarr picks the next best match, the way automatic search would, up to twice per book. With **Ask before downloading what it finds** on, the new release waits for approval instead. A setup problem, such as a downloads folder Narratarr can't see, isn't retried, since another release would only fail the same way. Switch it off under Settings → Search & sources. Asked for on the Discord by lv2code, contributed by curator8888.
- **Failed releases are marked.** A release that failed for a book is never picked automatically again, including the same torrent from another indexer, and **Pick a release** marks it **Failed before**, with the reason on hover. Releases you turned down say **Turned down**. You can still grab either on purpose.
- **Ratings on Library cards.** Books in your library show the same rating pill as Discover when they have a score. Contributed by curator8888.
- **Switches in Settings can be turned off again.** **Ask before downloading what it finds** and **Show ratings on book cards** could be switched on but not back off: the page left an unticked switch out when saving. Every switch now saves as on or off.
- **AudiobookBay: the rest of the hidden posts.** Some posts hide their inside as base64 within the post itself, and Narratarr lost the post while decoding it, so books like *The Eating Woods* still didn't show up. They do now, in searches and in details. Reported on the Discord by portrudeboyny, who also pointed at the fix.
- **Fill in missing details understands names that lead with their series.** A book named `Playing for Keeps #1 - Consider Me` is matched on Audible as *Consider Me*, as long as Audible has it in that series, and its name loses the prefix once the series fields hold it. Books checked before get one more look. Suggested on the Discord by arsenolupino.
- **Tidy your library on a tablet.** On a short screen, such as a tablet held sideways, the list of books in Preview changes was squeezed to nothing. The window now scrolls as a whole there, as it does on a phone. Reported on the Discord by arsenolupino.

## 0.9.3 — 2026-11-05

- **Ask before downloading what automatic search finds.** Turn on **Ask before downloading what it finds** under Settings → Search & sources, and a release found for a Wanted book waits under **Library → Awaiting approval** instead of downloading, with that release picked. Check its language, format and size, then **Approve** it, **Pick another**, or **Keep looking**: Narratarr goes back to searching and never picks that release again. A new **Release found** notification says what was found and who wanted the book. Off by default. Suggested by aarsenca.
- **Books already in Audiobookshelf count as yours.** Author pages and the Audible catalog mark books that are in your Audiobookshelf library with **In Audiobookshelf**, count them as in your library, and **Add all missing** leaves them out, even when Narratarr didn't download them. Suggested on the Discord.
- **Series that make sense on author pages.** Audible files an abridged edition under a series of its own, such as "Emperor (abridged)", and sometimes leaves a series out of a book's own record. Author pages now merge those series, show the unabridged edition when both exist, and put a book in the series that lists it, so *Nero* sits with *Tyrant* and *Inferno*. Reported on the Discord.
- **Set a book's series yourself.** Edit details now has Series, Book (its number in the series) and Year, and **Fill in from Audible** fills the empty ones from the matching Audible book for you to check before saving. They name the book's folder when you tidy.
- **Fill in missing details before you tidy.** Books imported from tags that don't say their series, narrator or year came out as singles under the Audiobookshelf-style layout. Settings → General → Tidy your library → **Fill in missing details** asks Audible for them, only for books whose title and author match exactly, and never overwrites what a book already has. Reported on the Discord.
- **AudiobookBay: posts the site hides as base64 are found.** Some posts arrive encoded for the site's own script to show; Narratarr now reads them too. Reported on the Discord by portrudeboyny.
- **More Audible stores.** Some books are only sold in another country, such as French titles on audible.fr. Choose **More Audible stores to search**, and everyone, listeners too, can switch the Audible catalog to one of them for a search, without changing the store for anyone else. A search that finds nothing in your main store tries the others in order and says where the results came from, and a book added from another store keeps its details from there. Suggested by aarsenca.

## 0.9.2 — 2026-11-04

- **A download client you haven't finished adding is never used.** A client saved before its address or API key was filled in could be picked as the default, or by a routing rule, and the download then failed with a connection error. Narratarr now passes over it for a client that works, and a rule pointing at one is skipped, with the reason shown when you test the rule. If nothing usable is left, the download says which client to finish and what it needs: an API key for Real-Debrid, AllDebrid, TorBox and Premiumize, or an address for the rest. Reported by Alvenzz, fixed by curator8888.

## 0.9.1 — 2026-11-04

- **Connecting to Audiobookshelf, SABnzbd and the rest now says what's wrong.** Instead of "Couldn't reach", Narratarr says whether no machine by that name could be found, nothing is answering on that port, nothing answered at all, or the address doesn't speak https. In Docker, typing `localhost` explains that it means Narratarr's own container, and asks for the IP address of the machine the app runs on.
- **SABnzbd by name.** SABnzbd turns away names it doesn't know (`http://sabnzbd:8080`, say), which Narratarr used to report as a wrong API key. It now says so, and how to fix it: use SABnzbd's IP address, or add the name under SABnzbd's Config → Special → host_whitelist.
- **Finding Audiobookshelf in Docker.** Find also looks on the machine Docker runs on, and for an `abs` container. When an address doesn't answer on the port you gave, Narratarr tries Audiobookshelf's usual ports too, so `audiobookshelf:13378` finds a container that listens on port 80 inside Docker, and says so. If Find comes up empty, it says why: from inside Docker, Narratarr can't search your home network, so type the IP address and port instead.

## 0.9.0 — 2026-11-04

- **Download routing.** Settings → Downloads now holds a list of download clients rather than one per kind, so you can have, say, Real-Debrid and qBittorrent side by side. **Routing** rules send a release to a particular client by the indexer that found it and whether it's an audiobook or an ebook, with its own category and folder if you like. Rules are checked top to bottom and the first match decides; anything else goes to the default client, and each client says whether it's the default for torrents or for Usenet. **Test** on a rule shows where a sample release would go. Discover shows on each result which client would take it. Your existing setup carries over as it is: with no rules, every download goes where it went before. Contributed by curator8888.
- A rule never sends a Usenet release to a torrent client: it's skipped for that release, and the log says why. With no Usenet client set up, a Usenet grab fails with a message saying so. A saved password stays with the machine it was entered for if a client's address changes, and only admins can see or change clients and rules. How it all works: [docs/download-routing.md](docs/download-routing.md).
- **Ratings on book cards.** Discover shows a star score on each book, from Audible's own average, and a new **Rating** sort puts the best-rated first. A score only appears when the book matches exactly; otherwise the card says **No Rating**, or **No Rating Available** when the book exists but nobody has rated it yet. Ratings are fetched in the background and kept, so they never slow a search: a new book's score shows up next time. On by default, and switched off under Settings → Search & sources → Rating metadata, which also sets the Audible storefronts it asks. Switched off, it makes no requests at all. Contributed by curator8888.
- Card details (format, size, length) stay on one line instead of wrapping.

## 0.8.8 — 2026-11-02

- **Tidy library.** Settings → General → Tidy your library moves the books already in your library into your folder layout (Audiobookshelf style, Author / Series / Title, or your own), named from Narratarr's details or the files' own tags. **Preview changes** lists every book's folder now and where it would go, with the parts that change picked out. You choose which books move, and **Undo** puts the last batch back.
- Every move is a rename on the same disk, so it's instant and Audiobookshelf keeps everyone's place in each book. A book's ebook moves with it or joins its new folder, and folders left empty are cleared away.
- Nothing risky happens quietly. Books whose new folder is taken, that would share a folder, that hold another book, that are downloading, or that would have to be copied to another disk are held back with the reason. Books with no author or title are marked **needs a look**, with a button to fix their details.
- Optionally, while tidying, add the cover, description and narrator files Audiobookshelf reads, and write the details into the audio files' tags (MP3, M4B, FLAC, Ogg, Opus) so every app agrees.

## 0.8.7 — 2026-11-01

- **Narratarr has a Discord**: <https://discord.gg/kB5EgmfBrA>, for help, ideas and news about new versions. It's linked from the sidebar, your account (on phones too), Settings → Updates and What's new.

## 0.8.6 — 2026-11-01

- **Preferred languages.** Settings → Search & sources → Languages: pick the languages your books should be in (say, German). Discover hides books it can tell are in another language, with one click to show them; automatic search never grabs a release in another language, and Pick a release shows each release's language, with the others faded (you can still grab them). Narratarr goes by what the source says, or the release name (`[German]`, `.GER.`, `Hörbuch`, `livre audio`…), never by words in the book's own title, and a book whose language it can't tell is never hidden.
- **Folder layout presets**: Author / Title, Author / Series / Title, and **Audiobookshelf style**, `{author}/{series}/Vol {series_number} - {year} - {title} {{narrator}}`, so Audiobookshelf reads the series, volume, year and narrator straight from the folder name. Double braces keep braces in a name.
- "Unknown Narrator" (or Author) only fills a folder that's that variable alone, so a book with no narrator gets no `{Unknown Narrator}` in its name.
- **An Unraid template**, with Unraid's usual shares and `nobody:users`. The README shows how to add it.

## 0.8.5 — 2026-11-01

- **A fresh look for Discover.** The search bar now says where it's looking ("in Audible catalog ▾") and switches sources from there. Sources are grouped by what they do (free downloads, your indexers, catalogs) with a dot showing which are ready. Audiobooks or Ebooks sits beside the heading. While you browse, one book gets a **Spotlight**, with what you already have by the same author, and a **New from authors you follow** shelf runs above the grid. Every cover shows where the book stands: In library, Downloading 42%, Awaiting approval, Wanted or Failed.
- **The Library** opens with any requests waiting for approval, which an admin can approve, give a release, or decline right there (a listener sees their own and can take them back). Then Continue listening, then everything, with new filters (Listening, Finished), a sort (recently added, recently listened, title, author), and a line under each book saying how far you are, who asked for it, or why it failed.
- **Authors & series**: each author shows how much of their work you have ("14 of 19 in your library") with tags like New book, Downloading or All caught up; followed series show as stacked covers. An author's page groups their books by series, in reading order, with the ones you don't have yet dimmed and one click from Wanted.
- **Activity** shows how many are downloading, waiting and finished today, who each download is for, and finished books grouped by day, with Try again on failures. A side panel shows requests waiting for approval and when Narratarr will next look for Wanted books.
- **The event log.** Settings → Notifications now shows the events Narratarr writes to `docker logs`, newest first, with where each one was sent: ✓ for delivered, ✕ with the reason when a destination failed, or "Log only". Filter by requests, starts, finishes or failures, search for a book or person, copy it, or download it as a `.log` file. It updates by itself while open, and keeps the most recent 500 events. A destination whose last send failed is highlighted.
- A book's details show a request's progress (Asked, Approval, Downloading, In your library) and the rest of its series in your library.
- Time left no longer reads "3h 60m".

## 0.8.1 — 2026-11-01

- **Approve what listeners ask for.** A listener's request now waits under **Library → Awaiting approval** until an admin approves it. Nothing is searched for or downloaded before then. If the listener picked a release, approving downloads exactly that one; otherwise Narratarr starts looking. Admins see a badge on Library, and the **Added to Wanted** notification goes out for every listener request, including a release they picked themselves, saying it's waiting. Requests made through the app API wait too, and still show as `wanted` to apps. This is on by default; turn it off under **Settings → Users → Requests**. While it's on, only admins follow authors and series, since following adds books by itself.
- **Listeners can take back their own requests**, until the book is in the library. Other people's requests, and books already downloaded, stay an admin's to remove.
- **TorBox and Premiumize** for torrents, alongside Real-Debrid and AllDebrid. TorBox connects with a short code, like AllDebrid, or an API key; Premiumize with its API key. Either can remove the torrent (and, for Premiumize, its files in your cloud) once Narratarr has the book. Narratarr only ever removes the folder a transfer made, never the folder it was put in.
- **More folder layout variables:** `{series}`, `{series_number}` and `{year}`, next to `{author}`, `{title}` and `{narrator}`. When a book doesn't have one, that part is left out along with the words around it, so `{author}/{series}/Vol. {series_number} - {title}` files a book that isn't in a series as just `Author/Title`. Settings has a button for each variable and previews a book with and without a series. Imports read series and year from the files' tags. The README lists every variable.
- Saving a folder layout with a variable Narratarr doesn't know, or one that would step outside the library folder, now explains what's wrong instead of quietly using the default.

## 0.8.0 — 2026-11-01

- **Notifications.** A new **Settings → Notifications** page sends word to **ntfy**, **Gotify**, **Discord** or any **webhook** when someone adds a book to Wanted (with who asked for it), and when a download starts, finishes or fails. Choose the events for each destination, and press **Test** to send one straight away. A webhook can carry headers (such as `Authorization: Bearer …`) and a JSON body of your own, with fill-ins like `{title}`, `{author}`, `{cover}`, `{username}` and `{event}`. AudioBookRequest's `{bookTitle}`, `{bookAuthors}` and `{bookCover}` work too.
- Tokens, header values and webhook addresses are kept hidden in Settings and stored where only Narratarr can read them. A notification that can't be sent never holds up a download: it's tried once more, then noted on its destination.
- **Events in the log.** Every request, download start, finished book and failure is now written to Narratarr's log (`docker logs`), so scripts can follow along even without notifications.
- **Torznab, for Jackett users.** Settings → Search & sources has a **Torznab** section for Jackett, Prowlarr's Torznab endpoint, or any indexer that speaks Torznab. It's searched alongside Prowlarr, or on its own: it gets a tab on Discover, Wanted books are looked for on it (in its ebook categories for ebooks), and the Audible and Open Library tabs appear with it alone. Its API key is kept out of every saved link, whatever name the indexer gives it. Contributed by curator8888.
- If an indexer can't be reached while you search Discover, Narratarr now says so instead of showing no results.

## 0.7.4 — 2026-10-31

- **Authors, not narrators.** Books you import now take their author from the **Artist** tag first, then **Album artist**, the same way Audiobookshelf reads them. Many audiobooks put the narrator in Album artist, which made Narratarr show the narrator as the author (and miss books by authors you follow). A name that's only the narrator never counts as the author, "Author, read by Narrator" is split in two, and Audible's narrator tag in M4B files is read too.
- **Edit details.** Open any book in your library and choose **Edit details** to correct its title, author or narrators. This fixes books imported before this update, and anything else that's off. Your files and folders stay as they are. Only admins can edit.
- **A download folder for each torrent client.** qBittorrent, Transmission and Deluge each have an optional **Download folder**, so Narratarr's books can be kept apart from your other downloads instead of landing in the client's default folder.
- **Transmission labels.** Torrents Narratarr sends to Transmission get a label (`audiobooks` by default, Transmission 3.0 or later), so you can filter them, like qBittorrent's category.

## 0.7.3 — 2026-10-31

- **AllDebrid.** Torrents can now go through AllDebrid as well as Real-Debrid. In **Settings → Downloads**, pick the AllDebrid tile and choose **Connect AllDebrid**: Narratarr shows a short code, you enter it on alldebrid.com (on any device where you're signed in), and you're connected. There's no API key to copy, and your password never reaches Narratarr. Pasting a key still works too.
- If AllDebrid wants you to approve a new location, or won't serve your server's address (it refuses some data-centre and VPN addresses), Narratarr tells you so in plain words instead of failing quietly.
- The torrent tiles are now grouped: **In the cloud** (Real-Debrid, AllDebrid) and **On this machine** (qBittorrent, Transmission, Deluge).

## 0.7.2 — 2026-10-30

- **Settings, in pages.** Settings is no longer one long scroll. It's six short pages (General, Search & sources, Downloads, Audiobookshelf, Users and Updates), with a menu that shows each one's state at a glance: which download clients are ready, whether Prowlarr and Audiobookshelf are connected, how many people can sign in, and whether an update is out. Each page has its own address, so the browser's Back button works.
- **A save bar that shows up only when it's needed.** Change something and a bar appears with how many changes are unsaved, **Discard** and **Save changes**. Moving between Settings pages keeps what you've typed.
- Torrent clients are now tiles that say which ones are ready, the download-folder mapping reads left to right, and Prowlarr's categories fold away until you need them.
- **Audiobookshelf** shows when it's connected, and **Check now** counts how many of your books it can see, right on the page.
- On a phone, Settings opens as a list. Each area has a page of its own with a way back, and the save bar sits above the tab bar.

## 0.7.1 — 2026-10-30

- **Ebooks on the Prowlarr tab.** Discover's Prowlarr tab has an **Audiobooks / Ebooks** switch, so you can browse and search ebook releases from all your indexers directly, not only through Wanted. Ebooks you download from there are filed as ebooks.
- **Which indexers have ebooks.** **Test** under Settings → Prowlarr now lists the indexers that offer ebooks, or says none do. When an ebook search, or a Wanted ebook, finds nothing because no indexer has an ebook category, Narratarr says so instead of "Nothing found yet".

## 0.7.0 — 2026-10-30

- **Ebooks.** Want any book as an **audiobook, an ebook or both**: choose when you add it to Wanted, or open a book in your library and press **Want it too** on the format you don't have. Ebooks are found in your indexers' ebook categories (`7020`, *Books › EBook*, by default; change it under **Settings → Prowlarr**), and one file is kept per book, preferring EPUB, then AZW3, MOBI and PDF.
- **Next to its audiobook.** The ebook goes into the audiobook's folder, or the audiobook into the ebook's, which is how Audiobookshelf shows the two as one book with both a player and a reader. Removing one format with its files leaves the other alone.
- **Open Library** on Discover, for books that never became audiobooks: trending, twelve subjects, and search. Its books are wanted as ebooks unless you pick otherwise.
- **Read in Narratarr.** EPUBs open in a built-in reader that turns pages like a book: two pages side by side on a wide screen, one on a phone. Tap or swipe the edges, or use the arrow keys. Choose Paper, Sepia or Night (or follow your system), the text size and the font, and one page or two on a wide screen. The contents show each chapter's number and where you are, and the footer shows the page and roughly how long the book has left. On a phone, the contents and the text and theme settings rise from the bottom, within reach of your thumb. It remembers your place, and **Continue reading** sits next to Continue listening in your library. PDFs open in your browser's viewer, and every ebook can still be downloaded for Apple Books, Kindle, Kobo or any reading app.
- Books from the internet can't do anything in the reader: their pages run no scripts, load nothing from outside Narratarr, and can't send forms.
- In your library, ebooks wear an **Ebook** badge, show their whole cover and how far you've read. Filter by format.
- **Import** brings in ebook files too, named from the EPUB itself where possible. An ebook can be left where it is.
- **API:** requests take an optional `format` (`audiobook` or `ebook`), and every request now says its format. Lists still show audiobooks unless an app asks for `format=ebook` or `format=all`, so apps built for 0.6.0 see exactly what they did. See `docs/api.md`.

## 0.6.0 — 2026-10-29

- **An API for apps: request books without opening Narratarr.** Apps such as audiobook players can sign in with your account and then search Audible's catalog, request a book, and follow it from Wanted to in your library. It's versioned (`/api/v1`) and only ever grows, so apps built on it keep working across releases. Developers: see `docs/api.md`, or `/api/v1/docs` on your server.
- **Apps signed in** appear under the account button, with when and where each was last used, and you can disconnect any of them. Changing your password, or an admin removing your account, disconnects every app too.
- Apps only need your password once, to sign in; after that they use tokens of their own. Those tokens only work on the API, so they can't touch settings or users. Tokens are stored only as hashes. A stolen refresh token gets the app signed out the moment it's used. Sign-ins, searches and requests have limits.
- **Harder to guess passwords.** Every sign-in attempt now counts before the password is checked, so a burst of simultaneous guesses can't slip past the limit. Attempts are limited per account as well as per address, and IPv6 addresses count by network. Your home network, and networks you've signed in from before, are never held back by the account limit, so nobody can lock you out just by knowing your username. Password checks run two at a time, so a flood of sign-ins can't exhaust memory, and checking your current password when changing it has the same limits.
- `NARRATARR_TRUSTED_PROXIES`: behind a reverse proxy, sign-in limits apply to each visitor rather than to everyone at once.
- **Audible searches find the best matches again.** Audible numbers its result pages from 0, and Narratarr was asking for page 1 first. Searches skipped the 40 most relevant results, Bestsellers and New releases started on their second page, and following an author missed their 50 newest books.
- Narratarr now remembers who requested each book.
- The web UI's internal API is no longer published at `/docs`.

## 0.5.6 — 2026-10-29

- **Audiobookshelf setup guide.** Settings → Audiobookshelf → *Setup guide* asks where Audiobookshelf runs (this machine or another) and how it's installed (Docker or directly), guesses both from what Narratarr can see, and shows the exact steps with your own folders filled in and a Copy button on every command. It ends with **Check now**, which asks Audiobookshelf to rescan and tells you how many of your books it can see, and which are missing.
- When Narratarr and Audiobookshelf share a server but talk over its public address, the guide suggests reconnecting through the machine itself, so Narratarr's key stays off the internet.

## 0.5.5 — 2026-10-29

- **Accounts.** Everyone signs in now. Admins run settings, download clients, imports and users; listeners browse, request and listen. Each person keeps their own place in every book and their own Continue listening shelf. Add people under **Settings → Users**; everyone can change their own password from the account button in the sidebar.
- **After updating,** Narratarr asks you to create the admin account the first time you open it, and your listening progress so far becomes that account's. From another network it also asks for the setup code in Narratarr's log. If you used `NARRATARR_PASSWORD`, it becomes the password of an admin account called `admin` instead.
- **Home network shortcut.** Settings → Users → *Don't ask for a password on my home network* skips sign-in for this machine and your LAN. Off by default, and never applies to requests through a reverse proxy.
- The installer creates the admin account as part of setup, and `narratarr users add|list|passwd|role|remove` manages accounts from a terminal, including resetting a forgotten admin password.

## 0.5.0 — 2026-10-29

- **Connect Audiobookshelf in a click.** Press **Find** and Narratarr looks for Audiobookshelf on this computer, in Docker and across your home network, or at an address you type, public IPs and domains included. Sign in once and it creates its own API key; your password isn't saved. Pick the library from a list instead of hunting for its ID. Plain-http addresses on the internet ask before sending a password.
- A rescan Audiobookshelf rejects (a revoked key, a deleted library) is now logged instead of silently ignored, and **Test** checks the connection.

## 0.4.1 — 2026-10-29

- **Deluge** alongside qBittorrent and Transmission for torrents. Deluge's web UI has no username, only a password; torrents are labelled `narratarr-<book id>` when its Label plugin is enabled, so Narratarr only ever removes torrents it added.

## 0.4.0 — 2026-10-29

- **Update button.** Narratarr checks GitHub once a day for a new release and shows a badge in the sidebar. Native installs can update themselves with one click; Docker users get the command to run. Turn the check off under Settings → Updates.
- **What's new** inside the app: this changelog, under Settings → Updates.

## 0.3.2 — 2026-10-29

- Discover loads three AudiobookBay pages at a time (27 books), since the site shows only 9 per page.

## 0.3.1 — 2026-10-29

A hardening release after a full review of the code.

- **Files are never lost.** Remove keeps files that exist nowhere else (a stopped move-import or Usenet download) and says where it put them; a download never overwrites a folder you already had; two books never share a folder; interrupted imports resume instead of wiping what was already moved; Stop and Remove wait for file work to finish; a torrent you (or another book) added is never deleted; same-named Real-Debrid files no longer overwrite each other.
- **Less leaves your machine.** Fonts are bundled, so the UI never contacts Google; pages send no referrer; release names stay home when smart search is off; error messages carry no URLs; passwords are fully masked; the settings file is private from its first byte.
- **The local API can't be driven by other websites**: cross-site requests and unknown hostnames are refused (`NARRATARR_HOSTS` for reverse proxies). Pointing a service at a new address drops its saved key. A warning is printed when Narratarr is reachable from the network with no password.
- **Bounded memory**: every cache has a size limit, background tasks are kept, a stuck download gives up after a week, cover and release fetches are size-capped.

## 0.3.0 — 2026-10-29

- **NZBGet** alongside SABnzbd for Usenet.
- **qBittorrent and Transmission** alongside Real-Debrid for torrents. Finished torrents are hard-linked into the library so they keep seeding.
- **Wanted list**: an Audible catalog tab to add any book, automatic searches on Prowlarr and LibriVox, and a release picker.
- **Follow authors and series**: new releases go to Wanted automatically.
- **Import books you already have** (copy, move or leave in place), plus a watched import folder.

## 0.2.0 — 2026-10-28

- **Prowlarr** as a Discover tab: one search covers every indexer.
- **SABnzbd** for Usenet releases, with path mapping for separate containers.
- Release names are matched to real books, so they're filed under the right author and title.

## 0.1.0 — 2026-10-28

First public release: LibriVox and Old-Time Radio sources, typo-tolerant search, one-click downloads, the built-in player, the guided installer and the Docker image.
