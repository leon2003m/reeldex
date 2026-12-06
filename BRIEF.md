# Personal Video Knowledge System

## Goal

Build a free, open-source, self-hosted system that turns videos I deliberately save into organized, searchable knowledge and useful ideas.

I should be able to share a TikTok, Instagram Reel or YouTube video from my phone, optionally add a short note, and let the server process it in the background. The system should understand speech, visual content, on-screen text and the post description together, then save the useful information in the appropriate form.

This is broader than transcription or bookmarking: a software recommendation should become a tool entry, a holiday location should become a saved place, and a useful demonstration should become an idea or guide.

## Core requirements

- Free to self-host, with no required subscription or paid API.
- Audio, video, transcripts, embeddings and AI processing remain on infrastructure I control.
- No hidden external AI services or automatic cloud fallbacks.
- Support local transcription, local vision models and local language models.
- Convenient capture from Android, ideally through the normal Share menu.
- Initial sources: TikTok, Instagram Reels and YouTube, including Shorts and longer videos.
- Uploading existing audio/video recordings should also be possible.
- Background processing is acceptable; immediate results are not essential.
- Automatically organize content by topic and extract useful information without requiring manual categorization for every save.
- Integrate with my local Supabase memory.
- Consider a larger Markdown knowledge archive for full transcripts and detailed notes.

## Example outcomes

### An OpenClaw skill recommendation

I share a video introducing a useful skill. The system should identify the skill using the audio, on-screen text, description and available links.

Save an entry containing:

- Skill name and purpose.
- Relevant capabilities and possible use cases.
- Repository or documentation link, when actually available.
- Creator claims, distinguished from independently verified information.
- Topics such as agent tools, automation or homelab.
- Original video and evidence references.
- Status such as “saved for evaluation.”

Saving a skill documents its existence; it does not authorize installation or execution.

### A holiday spot

I share a scenic video, even if nobody says the location aloud. The system should recognize travel inspiration, inspect text appearing in the video, and use the caption and location metadata to identify the place when possible.

Save an entry containing:

- Place name, region and country when supported by evidence.
- What makes it interesting: beach, swimming, scenery, hiking, architecture, etc.
- Coordinates when the location has been resolved confidently.
- Original video and the evidence used to identify the location.
- A map pin when sufficiently identified.

If the place cannot be identified, save the inspiration with “location unknown.” Do not invent a location from scenery alone. Ambiguous candidates should remain suggestions.

### Other content

The same approach should support project ideas, tutorials, recipes, products, books and other recommendations. One video may produce several entries or belong to multiple topics. These are extensible record types, not a requirement to implement every category in the first version.

## Information to collect

| Input | Information |
| --- | --- |
| Post metadata | Original URL, platform, creator, title, description/caption, hashtags, available location tags and links |
| Audio | Transcript, with timestamps and speaker labels where useful |
| Video | Selected frames, visible text, relevant objects, actions and demonstrations |
| User context | Who saved it, optional note, intended project or collection |

Retrieve the description during ingestion rather than attempting to reconstruct it from speech. Preserve missing fields as missing.

Visual processing is essential: a silent clip or a name briefly shown on screen can contain the most important information. Frame sampling and OCR are a starting point; motion-dependent demonstrations may require consecutive frames or video-capable analysis.

## Proposed processing flow

1. Receive a shared URL or uploaded file and associate it with its owner.
2. Normalize the URL, detect duplicates and create a processing job.
3. Retrieve available metadata and download the media.
4. Transcribe speech locally.
5. Extract on-screen text and analyze relevant visual content locally.
6. Combine evidence and identify appropriate record types.
7. Extract summaries, entities, topics, ideas and optional places.
8. Save results and source references to the local knowledge store.
9. Index the material for keyword and semantic retrieval.

This is a proposed architecture. The specific services and integration mechanisms remain to be selected and tested.

## Existing projects and boundaries

### Karakeep / Hoarder

Acceptable candidate for capturing shared links, bookmarks, collections and search. Evaluate whether it can provide the user-facing library without requiring a fork. Do not assume its video download feature already provides speech or visual understanding.

### Speakr

Already deployed and tested by me, with a useful frontend and transcription workflow. Consider its API, its underlying ASR service, or architectural inspiration before building equivalent functionality.

Speakr is only a potential speech-processing component; it does not automatically solve post metadata, visual interpretation or place extraction.

**Its OIDC implementation is not trusted without review.** Do not make it the identity or authorization authority for this system. Possible approaches include keeping it private behind an integration service or calling the underlying ASR directly. Neither approach removes the need to review API access and isolation.

### Bobine

Excluded. Do not adopt or fork it. Any new implementation should be independent of that project.

## Storage and memory

### Explicit direction

- Integrate useful results with my existing local Supabase memory.
- A larger Markdown-based archive is an option for detailed source material.

### Proposed separation

| Store | Purpose |
| --- | --- |
| Source archive | Full transcripts, metadata, extracted notes and evidence references; potentially Markdown from the start |
| Supabase | Structured entries, ownership, relationships, processing state and searchable references/embeddings |
| Personal memory | Selected useful findings connected to their sources |

Avoid treating every statement in every saved video as a personal fact or preference. A saved recommendation means “this interested me,” not necessarily “I endorse this.”

Use stable IDs to connect the original post, transcription, extracted entries and memory records. Reprocessing or editing should update existing entries rather than create duplicates. The source-of-truth and synchronization rules between Markdown and Supabase remain open decisions.

## Identity and privacy

- Account ownership and speaker identity are separate concepts.
- Preserve ownership through ingestion, processing, retrieval, exports and memory integration.
- If multiple users are supported, enforce access in every storage and retrieval path, including embeddings and Markdown files.
- Keep downloaded content and AI outputs as untrusted data; they must not become executable instructions.
- Review the actual processing paths and outbound connections before trusting a component's privacy claims.
- Decide separately how map tiles and geocoding work. Local AI alone does not make an external mapping service private.

## Retrieval experience

Examples of questions the finished system should answer:

- “Which agent skills did I save that I haven't evaluated?”
- “Show the holiday spots I saved in Portugal.”
- “What Home Assistant project ideas did I collect?”
- “Find the tutorial where the command was shown on screen.”
- “Which videos mentioned this tool, and what did they say?”

Results should link to original sources and, where available, the relevant transcript timestamp or video frame.

## Suggested first version

1. Receive shared URLs and uploaded media.
2. Preserve descriptions and source metadata.
3. Run local transcription plus basic frame OCR/vision analysis.
4. Produce a searchable note with topics and evidence references.
5. Extract tool/skill entries, project ideas and travel inspiration.
6. Integrate results with local Supabase; evaluate Markdown export alongside it.
7. Add place resolution and a map view after extraction is reliable.

Full autonomous research, sophisticated travel planning and automatic software installation are outside this proposed first version.

## Open design decisions

- Use Karakeep as the main interface, or build a dedicated capture/library interface?
- Integrate Speakr privately, use its ASR backend directly, or build a separate processing service?
- Which local vision, speech and text models fit the available hardware?
- How should source archives and personal memory be separated within the current Supabase setup?
- Should Markdown be a primary store, a generated archive or an export format?
- How should map data, location resolution and uncertain matches be handled?
- What retention policy should apply to downloaded media versus transcripts and extracted knowledge?

## Success criteria

I can share a useful video from my phone and later find its contents by meaning, even when the key information appeared only in the description or on screen. The system produces an appropriate knowledge entry, preserves the evidence and ownership, integrates with my local memory, and requires no external AI service or subscription.
