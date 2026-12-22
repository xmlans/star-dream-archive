import { localized, msg, str } from "@lit/localize";
import { html, LitElement, nothing, type PropertyValues } from "lit";
import { customElement, property, query, state } from "lit/decorators.js";

import {
  formatClock,
  loadProgress,
  loadRate,
  PLAYBACK_RATES,
  resumeTime,
  saveProgress,
  saveRate,
} from "@/features/sd/media-progress";

const SAVE_EVERY = 5;

let playing: HTMLAudioElement | null = null;

/** The browser's own player, plus a speed choice and a remembered position. */
@customElement("btrix-sd-audio")
@localized()
export class SdAudio extends LitElement {
  @property({ type: String }) mediaId = "";
  @property({ type: String }) name = "";
  @property({ type: String }) src = "";
  @property({ type: Boolean }) allowDownload = false;

  @state() private failed = false;
  @state() private saved = 0;
  @state() private rate = 1;

  @query("audio") private readonly audio?: HTMLAudioElement | null;

  private lastSave = 0;

  // Uses the styles of the page around it
  protected createRenderRoot() {
    return this;
  }

  connectedCallback() {
    super.connectedCallback();
    this.rate = loadRate();
    window.addEventListener("pagehide", this.save);
  }

  protected willUpdate(changes: PropertyValues<this>) {
    // Another page of the list can reuse this player
    if (changes.has("mediaId")) {
      this.saved = resumeTime(loadProgress(this.mediaId), Infinity);
      this.failed = false;
      this.lastSave = 0;
    }
  }

  disconnectedCallback() {
    this.save();
    window.removeEventListener("pagehide", this.save);
    super.disconnectedCallback();
  }

  private readonly save = () => {
    const audio = this.audio;
    // Before the first play there is nothing new to remember
    if (!audio?.currentTime) return;
    this.lastSave = audio.currentTime;
    saveProgress(this.mediaId, {
      time: audio.ended ? 0 : Math.floor(audio.currentTime),
    });
  };

  render() {
    return html`<div class="listen">
      <audio
        controls
        preload="none"
        aria-label=${this.name}
        src=${this.src}
        controlslist=${this.allowDownload ? "" : "nodownload"}
        @loadedmetadata=${(e: Event) => {
          const audio = e.currentTarget as HTMLAudioElement;
          audio.playbackRate = this.rate;
          const time = resumeTime(loadProgress(this.mediaId), audio.duration);
          // Unless the visitor has already picked another place
          if (time && !audio.currentTime) audio.currentTime = time;
          this.saved = 0;
        }}
        @play=${(e: Event) => {
          const audio = e.currentTarget as HTMLAudioElement;
          if (playing !== audio) playing?.pause();
          playing = audio;
        }}
        @timeupdate=${(e: Event) => {
          const { currentTime } = e.currentTarget as HTMLAudioElement;
          if (Math.abs(currentTime - this.lastSave) >= SAVE_EVERY) this.save();
        }}
        @pause=${this.save}
        @ended=${this.save}
        @error=${() => (this.failed = true)}
      ></audio>
      <div class="listen-tools">
        <label>
          ${msg("Speed")}
          <select
            @change=${(e: Event) => {
              this.rate = Number((e.currentTarget as HTMLSelectElement).value);
              if (this.audio) this.audio.playbackRate = this.rate;
              saveRate(this.rate);
            }}
          >
            ${PLAYBACK_RATES.map(
              (rate) =>
                html`<option value=${rate} ?selected=${rate === this.rate}>
                  ${rate}×
                </option>`,
            )}
          </select>
        </label>
        ${this.saved
          ? html`<span
              >${msg(str`Continues from ${formatClock(this.saved)}`)}</span
            >`
          : nothing}
      </div>
      ${this.failed
        ? html`<small>${msg("Audio playback failed.")}</small>`
        : nothing}
    </div>`;
  }
}

declare global {
  interface HTMLElementTagNameMap {
    "btrix-sd-audio": SdAudio;
  }
}
