/* midisynth: renders one Standard MIDI file with a SoundFont (PSPURP: AGS music for the PSP, whose player has no
 * MIDI instruments).
 *
 *   midisynth <font.sf2|.sf3> <max seconds> <loop 0|1>  < song.mid  > song.f32
 *
 * Output: 32-bit float little-endian, stereo, 44.1 kHz, not clipped (the caller sets the level).
 * loop 1: exactly the song's length (its end-of-track time), so the repeat stays in time; the last 10 ms fade out.
 * loop 0: the last notes ring out (at most TAIL seconds more).
 * Exit codes: 2 usage, 3 font, 4 not a MIDI file / no notes, 5 longer than <max seconds>, 6 out of memory / output.
 *
 * Synthesizer: TinySoundFont (tsf.h, tml.h; MIT), stb_vorbis for .sf3 fonts (public domain / MIT). */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

#define STB_VORBIS_HEADER_ONLY
#include "stb_vorbis.c"
#define TSF_IMPLEMENTATION
#include "tsf.h"
#define TML_IMPLEMENTATION
#include "tml.h"

#define RATE 44100
#define BLOCK 64            /* events start on this grid at worst: 1.5 ms */
#define TAIL 6
#define FADE (RATE / 100)
#define MAX_MIDI (16 << 20)

static float buf[BLOCK * 2];

static unsigned char *read_all(int *size)
{
    size_t n = 0, cap = 1 << 16, r;
    unsigned char *d = malloc(cap);
    while (d && (r = fread(d + n, 1, cap - n, stdin)) > 0) {
        n += r;
        if (n > MAX_MIDI) { free(d); return NULL; }
        if (n == cap) {
            unsigned char *e = realloc(d, cap *= 2);
            if (!e) free(d);
            d = e;
        }
    }
    *size = (int)n;
    return d;
}

static int volume[16], expression[16];

/* channel volume and expression: squared (SoundFont 2.01 section 8.4.6), not TinySoundFont's cube */
static void set_volume(tsf *f, int ch)
{
    const float g = volume[ch] / 127.0f * (expression[ch] / 127.0f);
    tsf_channel_set_volume(f, ch, g * g);
}

static void control(tsf *f, int ch, int cc, int value)
{
    switch (cc) {
    case 7:
        volume[ch] = value;
        set_volume(f, ch);
        break;
    case 11:
        expression[ch] = value;
        set_volume(f, ch);
        break;
    case 39: case 43:           /* the fine halves of the two above: not audible */
        break;
    case 121:                   /* reset all controllers keeps volume, pan and bank (MIDI RP-015) */
        expression[ch] = 127;
        set_volume(f, ch);
        tsf_channel_set_pitchwheel(f, ch, 8192);
        tsf_channel_set_sustain(f, ch, 0);
        tsf_channel_midi_control(f, ch, 101, 127);
        tsf_channel_midi_control(f, ch, 100, 127);
        break;
    default:
        tsf_channel_midi_control(f, ch, cc, value);
    }
}

static void event(tsf *f, const tml_message *m)
{
    switch (m->type) {
    case TML_PROGRAM_CHANGE:
        tsf_channel_set_presetnumber(f, m->channel, m->program, m->channel == 9);
        break;
    case TML_NOTE_ON:           /* velocity 0 ends the note */
        tsf_channel_note_on(f, m->channel, m->key, m->velocity / 127.0f);
        break;
    case TML_NOTE_OFF:
        tsf_channel_note_off(f, m->channel, m->key);
        break;
    case TML_PITCH_BEND:
        tsf_channel_set_pitchwheel(f, m->channel, m->pitch_bend);
        break;
    case TML_CONTROL_CHANGE:
        control(f, m->channel, m->control, m->control_value);
        break;
    }
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "usage: midisynth <font> <max seconds> <loop 0|1> < song.mid > song.f32\n");
        return 2;
    }
    const long long max = (long long)(atof(argv[2]) * RATE);
    const int loop = atoi(argv[3]);
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    int size = 0, notes = 0;
    unsigned int last = 0;
    unsigned char *mid = read_all(&size);
    if (!mid) { fprintf(stderr, "cannot read the MIDI file\n"); return 4; }
    tml_message *song = tml_load_memory(mid, size);
    free(mid);
    if (song) tml_get_info(song, NULL, NULL, &notes, NULL, &last);
    if (!song || !notes) { fprintf(stderr, "not a MIDI file, or one without notes\n"); return 4; }
    const long long end = (long long)last * RATE / 1000;
    if (end > max) { fprintf(stderr, "longer than %s seconds\n", argv[2]); return 5; }

    tsf *f = tsf_load_filename(argv[1]);
    if (!f) { fprintf(stderr, "cannot load the sound font\n"); return 3; }
    tsf_set_output(f, TSF_STEREO_INTERLEAVED, RATE, 0.0f);
    if (!tsf_set_max_voices(f, 256)) return 6;
    for (int c = 0; c < 16; c++) {
        if (!tsf_channel_set_presetnumber(f, c, 0, c == 9)) return 6;
        volume[c] = 100;        /* General MIDI power-on state */
        expression[c] = 127;
        set_volume(f, c);
    }

    const tml_message *m = song;
    const long long stop = loop ? end : end + TAIL * RATE;
    long long at = 0;
    while (at < stop) {
        for (; m && (long long)m->time * RATE / 1000 <= at; m = m->next) event(f, m);
        if (at >= end) {            /* the song is over: let the notes ring out */
            if (at < end + BLOCK) for (int c = 0; c < 16; c++) tsf_channel_note_off_all(f, c);
            if (!tsf_active_voice_count(f)) break;
        }
        int n = BLOCK;
        if (stop - at < n) n = (int)(stop - at);
        tsf_render_float(f, buf, n, 0);
        for (int i = 0; i < n; i++) {
            const long long left = stop - (at + i);     /* 1 at the last sample */
            if (left <= FADE) {
                const float g = (float)(left - 1) / FADE;
                buf[i * 2] *= g;
                buf[i * 2 + 1] *= g;
            }
        }
        if (fwrite(buf, 8, n, stdout) != (size_t)n) { fprintf(stderr, "cannot write\n"); return 6; }
        at += n;
    }
    if (fflush(stdout)) return 6;
    tsf_close(f);
    tml_free(song);
    return 0;
}

#undef STB_VORBIS_HEADER_ONLY
#undef L        /* stb_vorbis has its own short macros */
#undef C
#undef R
#include "stb_vorbis.c"
