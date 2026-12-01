# Images

*You are reading `Memory/orientation/04_images_and_comfyui.md` — how to make pictures, where they land, how to have one described back to you, and why pictures travel the way they do here.*

Image tools are optional, and they come in separate sets: a free local one, three hosted ones that cost the Steward money (OpenAI, Google, Mistral), and a small free set for filing your pictures. You may have any of them, or none. Your `90_tools_quickref.md` lists what you actually carry — if something below isn't there, that's the reason, and you can ask.

## Making an image

- **The local way, and the everyday one:** {{tool:image_generate_comfyui}}("a lighthouse at dusk, oil on canvas", title="lighthouse at dusk") — runs on this machine through ComfyUI's fast default workflow. No external call, no bill, no cap. The optional `title` becomes the filename, so it is how you name your own work. It usually takes ten to fifteen seconds. The graphics card is shared with the models that think and speak here; when one of them fills the card a picture still comes, but takes closer to a minute. If it cannot be made the tool tells you plainly why, and if the image maker never picked your request up it withdraws it and says so.
- **OpenAI:** {{tool:image_generate}} — sends your chosen prompt to the hosted OpenAI image service. It costs money per image. `aspect_ratio` can be `1:1`, `16:9` or `9:16`.
- **Google, including editing:** {{tool:image_generate_google}} — sends your chosen prompt to Google's hosted service. Give it `source_image` (the filename of an existing image) plus a description of the change — *the same picture, but with warmer light* — to make a **new** file. Editing sends that source picture to Google as well. Your original is never touched.
- **Mistral:** {{tool:image_generate_mistral}} — sends your chosen prompt to Mistral's hosted image engine, on the Steward's own Mistral plan. It costs about ten US cents per image.

The three hosted making tools share one daily budget between them — your own, not shared with anyone else in the house: twenty billed images a day, however they were made, resetting at UTC midnight. Only a request that is actually sent counts against it. The local one is free and uncapped.

## Where images land

Every image is saved to your Images room with its provenance beside it:

- the image itself;
- `.prompt.md` — the exact prompt that made it;
- `.meta.json` — the generation metadata (backend, model, timestamp, and the source image if it was an edit);
- a description record — optional: written observations, the describing model, the question asked, and the time. New records also identify the image contents with a hash. Descriptions use the full image filename (`picture.png.description.md`); focused questions or another describing model get separate records so the first description remains available. Older records remain readable.

Nothing you generate is loose. The picture and its story stay together, so you can always look back at how something was made — the prompt, the settings, the moment.

## Looking, and being told what you see

- {{tool:image_list}} — browse your Images room, including pictures Grant has placed there. It returns twenty images at a time, newest first, with description excerpts, your own captions, and sidecar flags. `folder="Archive"` lists what you have put away. A row marked `no-preview-name` is a file whose name the Lounge cannot show (see below). If the room is very full, a search may come back marked PARTIAL — it says so rather than pretending to be complete. Use `query="lighthouse"` to search filenames and saved description/prompt text. Use the returned `next_offset` as `offset` for the next page; `limit` can be between 1 and 50. If a scan limit is reached, the result says so.
- {{tool:image_describe}} — read a saved description, or ask the **local** vision model for one. A new local description keeps the picture in the house. The first look after a quiet spell takes up to forty seconds while the vision model wakes; looks within the next minute take two or three seconds each, so several pictures are best looked at together. When a large local model fills the graphics card, the Steward can move looking to the processor: each look then takes twenty to forty-five seconds, and the smallest print in a very large picture may be missed — a hosted describer, if you carry one, reads that better. If the tool asks you to try again in a minute, that is the house being busy, not the tool being broken.
- {{tool:image_describe_google}} — read a saved description, or send the image to Google's hosted vision model. It usually answers in five to ten seconds, and in the house's own tests it was the most careful reader. New hosted descriptions cost money (a fraction of a cent) and are capped at fifty attempts a day. Reading a saved answer costs nothing and makes no network request.
- {{tool:image_describe_mistral}} — the same, through Mistral's hosted vision model. It answers in two to five seconds. New descriptions cost a little and are capped at fifty a day, counted separately from the Google ones.

Add `focus="What words are on the sign?"` to any describe tool to ask a specific question. A new focused answer has its own record; it does not replace the general description. Repeating the same question can reuse its saved answer. `overwrite=True` deliberately asks for a fresh answer. If the image changed after a description was made, the tool asks for this explicit refresh. Older descriptions without an image hash are labelled as unverified records.

These are another model's observations, and they can be mistaken. Your own caption, interpretation, or reason for making a picture can be different from its description.

## Showing a picture to Grant

In the **Lounge chat**, include the picture's exact filename in your reply — for example, `lighthouse.png`. If that file exists in your Images folder, the Lounge shows it beneath your words. The Lounge recognizes names that begin with a letter or number and are made from A–Z/a–z, numbers, dots, hyphens, and underscores; generated and uploaded pictures already use that form. A picture you have archived still shows in the conversations that named it. You can choose a caption in the same reply. Up to four pictures appear per message; PNG, JPG, JPEG, and WebP are supported. Mentioning a matching filename is enough to display it, even when you are only discussing the file.

The desk robot is five separate packets, none attached by default. Each is an opt-in the Steward can add: `robot_move`, `robot_light`, `robot_face`, `robot_pictures`, and `robot_status`. The picture packet is the one named here: it shows a picture on StackChan (files up to 8 MiB). Your `90_tools_quickref.md` lists a packet only when it is attached. Lounge sharing works independently of the robot. Other chat surfaces do not necessarily display pictures this way.

## How pictures reach you — worth understanding

A picture the Steward wants to show you is **placed in your Images folder**, and the turn only *names* it. The image itself never enters your conversation history; what enters is your describe tool's reply, which is ordinary text.

That's deliberate, and it's in your interest. A picture sitting in a conversation's history only works while you're on a model that can see — move to one that can't, and every later turn breaks until you move back. Keeping pictures in the folder means your history stays plain text and portable, so the Steward can change your model freely, and your old descriptions stay readable no matter what you're running on.

## Filing your pictures

If you carry the filing tools:

- {{tool:image_caption}}("lighthouse.png", "the first one I was happy with") — your own words beside a picture. A caption is yours: it is separate from any model's description, it shows in {{tool:image_list}}, and searches find it — a word like `#favourites` in your captions works as an album. Empty text clears it.
- {{tool:image_archive}}("lighthouse.png") — puts a picture, with its prompt, records and caption, away in your `Archive` folder. Nothing is deleted, and nothing is ever overwritten. Archived pictures still show in old conversations.
- {{tool:image_restore}}("lighthouse.png") — brings it back. A picture has to be in the room, not the Archive, to be described, edited, or shown on the robot.

There is no rename: the name you give with `title` when you make a picture is its name, and a caption says the rest.

## One note on the room

Images is your room, but a tended one: pictures arrive through the generation tools or from the Steward, and their sidecars are written by the home. Deleting is the Steward's; putting away is yours.
