# Product

## Register

product

## Users

- The developer of Jarvis, at a desk (often in the evening) with a laptop next to the ESP32-S3 prototype. They talk to Jarvis from the browser to test it, tune its voice and persona, and read transcripts and latency to debug.
- Their hardware partner, who flashes the device and tests it by voice. While the partner tests, the developer watches the log on this page live.

The job on this page: have a test conversation, see exactly what was heard, what was answered and where the seconds went, and change the voice or brain without reflashing.

## Product Purpose

The web console of a push-to-talk voice assistant (ESP32-S3 device, server at bca.ai.id/jarvis). It simulates the device in the browser (same audio protocol), shows every conversation from every device, and holds the runtime settings (TTS chain, voices, speech rate, model, persona). Success: a problem reported by the partner ("it misheard me", "it's slow") can be diagnosed from this page in seconds.

## Brand Personality

Precise, calm, quietly futuristic. Like a well-made piece of audio or test equipment at night: futuristic through precision and restraint, never through glow, neon or sci-fi decoration. Indonesian, casual-polite UI copy (matches Jarvis's own voice: aku/kamu, short sentences).

## Anti-references

- Movie "J.A.R.V.I.S." HUDs: cyan-on-navy rings, scanlines, glowing everything.
- Neon-on-black "AI" pages, purple gradients, glassmorphism.
- Generic SaaS dashboards: identical cards, big-number hero metrics.
- Terminal cosplay: green phosphor text, fake command prompts.

## Design Principles

1. Instrument, not decoration: every visual element reports a state or a measurement (mic level, output level, where latency went).
2. The voice loop comes first; diagnosis is one glance away, never a separate mode.
3. Calm by default, loud only for state changes (recording, error).
4. Custom where it adds clarity, standard where behavior is expected: custom-drawn controls keep native keyboard and screen-reader behavior.

## Accessibility & Inclusion

WCAG 2.2 AA contrast on text, visible focus everywhere, full keyboard use (Space to talk, arrow keys in pickers), state never conveyed by color alone, prefers-reduced-motion respected.
