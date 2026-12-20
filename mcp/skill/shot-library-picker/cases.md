# Rough cuts, the client's changes, reference pictures

## A rough cut, the client's changes after the first pick

A rough cut (its frames, a contact sheet or a shot list) comes first: map it line by line as keep, replace (a wrong year, a wrong place, text no longer fitting) or gap, then search only for the replacements and gaps. Frames of the user's or client's video never go to image search.

- The lines are the newest script's. A cut made from an older script lacks some of them: each is a gap with a full search (steps 4-7).
- Judge a cut shot as step 6 judges a pick: its year, its name, its place in the frame. A look-alike under a year or a name is "replace".
- Keep: no search for it. The answer says, line by line, what stays, what goes and why.
- Only a video file, no frames: ask for a contact sheet or a shot list.

"Replace the shot at 0:14", "less archive in the opening". Do not rework the first collection: the bridge cannot take a shot or a link (an archive clip, a YouTube video, a photo) out, and the client may have approved the rest as it stands.

1. Open the collection with shots_collections (id; every page) and find the line by its caption. " picked" is a choice already made: leave it unless the change names it.
2. Search that line again (steps 4-7), steered by the change's words. Leave out what the collection already holds for it: compare shot, clip and video ids.
3. Replacements go into the same collection, however many: add them with the line's exact caption: a shot added later joins its line in the collection, it does not go to the end. pick: true on the best. A line keeps its caption even when its time or words changed: an item under another caption is refused. A new script line gets a new caption and its Storyboard texts (topic "storyboard", that line alone).
4. The card being replaced changes by place: {place, pick: false}; {place, note: "<caption> (reserve)"} if it still fits as a spare; {place, t, end} for a right video at a wrong moment. Places shift with every add: read the collection again before each such call. A plainly wrong card stays too. Say which shot or link to drop, by caption and title: the user removes it on the collection page.
5. Only when the user asks for a separate version, make a new collection "<name> v2" and add the kept shots and the replacements in script order. Kept archive clips, YouTube videos and photos go in with the same shots_collection_add (clip; video with its t; url with its title). If the service no longer remembers a clip or a video, find it again with the same search, then add it. The pages opened in step 1 let the bridge add its shots and clips without a new search. Give again a range's to, a video's end, pick: true and the (reserve) note; a shot with moved edges comes back with its own edges: say so. Fill the Storyboard again. The first collection stays as it was.

Answer with the collection link and only the changed lines: what was added, what went to the reserve, what to remove.

## A reference picture or a moodboard

The library is searched by words. Describe the reference as a scene and a look: who or what, doing what, where, the light, the framing, the colour. Search with that. Then take the closest shot and call shots_similar from it: similar shots are found by the picture itself. Say which shot you started from.

- shots_similar finds library shots only and takes step 5's filters (no, min, per_film, not_film). For the archive, YouTube and photos the description is the query.
- A moodboard for the whole video steers every line's ideas (step 2); a picture pinned to one line is one more idea of that line.
- The picture itself is uploaded nowhere.
