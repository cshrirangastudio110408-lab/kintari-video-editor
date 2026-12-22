import json, os, subprocess, sys

def run(cmd):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError('command failed: ' + cmd + '\n' + r.stderr[-2000:])
    return r.stdout

def send_callback(status, reason=''):
    url = os.environ.get('CALLBACK_URL', '')
    secret = os.environ.get('CALLBACK_SECRET', '')
    if not url or not secret:
        print('callback skipped: no URL or secret configured')
        return
    try:
        import requests
        payload = {
            'status': status,
            'production_id': os.environ.get('PRODUCTION_ID', ''),
            'run_id': os.environ.get('GITHUB_RUN_ID', ''),
            'run_url': os.environ.get('GITHUB_RUN_URL', ''),
            'file_name': ('Kintari_' + os.environ.get('PRODUCTION_ID', '') + '_Final.mp4') if status == 'success' else '',
            'reason': reason,
        }
        r = requests.post(url, json=payload, headers={'X-Kintari-Secret': secret}, timeout=60)
        print('callback response', r.status_code)
    except Exception as e:
        print('callback failed:', e)

def make_srt(submaker):
    try:
        return submaker.get_srt()
    except Exception:
        pass
    try:
        return submaker.merge_cues()
    except Exception:
        return ''

def process():
    import requests
    prod = os.environ.get('PRODUCTION_ID', '')
    scene_urls = json.loads(os.environ.get('SCENE_URLS', '[]') or '[]')
    wan_prompts = json.loads(os.environ.get('WAN_PROMPTS', '[]') or '[]')
    if not isinstance(scene_urls, list) or len(scene_urls) == 0:
        raise RuntimeError('no scene image URLs provided')

    scene_files = []
    last_image_at = 0.0
    import time
    for i, u in enumerate(scene_urls):
        if not u:
            continue
        content = None
        for attempt in range(6):
            gap = 46.0 - (time.time() - last_image_at)
            if gap > 0:
                print('pacing: waiting %.0fs before next free image request' % gap)
                time.sleep(gap)
            try:
                r = requests.get(u, timeout=180)
                if r.status_code in (402, 429, 503):
                    try:
                        retry_after = float(r.headers.get('Retry-After') or 45)
                    except ValueError:
                        retry_after = 45.0
                    retry_after = max(retry_after, 45.0 if r.status_code == 402 else 10.0)
                    print('image %d got HTTP %d, retrying in %.0fs' % (i + 1, r.status_code, retry_after))
                    last_image_at = time.time()
                    time.sleep(retry_after)
                    continue
                r.raise_for_status()
                if len(r.content) < 10000:
                    raise RuntimeError('scene image too small or invalid: ' + str(u))
                content = r.content
                break
            except requests.RequestException as e:
                print('image %d attempt %d failed: %s' % (i + 1, attempt + 1, str(e)[:200]))
                last_image_at = time.time()
                time.sleep(15.0)
        if content is None:
            raise RuntimeError('could not download scene image after retries: ' + str(u))
        p = 'work/scene_%d.png' % (i + 1)
        open(p, 'wb').write(content)
        scene_files.append(p)
        last_image_at = time.time()
        print('downloaded', p, len(content), 'bytes')
    if not scene_files:
        raise RuntimeError('no scene images downloaded')

    import asyncio
    import edge_tts
    voicces = [
        ('en-IN-NeerjaNeural', os.environ.get('VOICE_EN', '').strip()),
        ('hi-In-SwaraNeural', os.environ.get('VOICE_HI', '').strip())),
        ('kn-In-SapnaNeural', os.environ.get('VOICE_KN', '').strip())),
    ]
    voice_files = []
    primary_srt = ''
    for idx, item in enumerate(voices):
        voice, text = item
        if not text:
            print('no text for language slot', idx)
            continue
        mp3 = 'work/voice_%d.mp3' % idx
        submaker = edge_tts.SubMaker()
        async def gen():
            com = edge_tts.Communicate(text, voice)
            with open(mp3, 'wb') as f:
                async for chunk in com.stream():
                    if chunk['type'] == 'audio':
                        f.write(chunk['data'])
                    elif chunk['type'] == 'WordBoundary':
                        submaker.feed(chunk)
        asyncio.run(gen())
        if not os.path.exists(mp3) or os.path.getsize(mp3) < 1000:
            raise RuntimeError('voiceover generation failed for voice ' + voice)
        if not voice_files:
            primary_srt = make_srt(submaker)
        voice_files.append(mp3)
        print('voiceover ok for', voice)
    if not voice_files:
        raise RuntimeError('no voiceover text provided for English, Hindi or Kannada')
    primary_voice = voice_files[0]

    srt_text = os.environ.get('SUBTITLES_SRT', '').strip()
    if not srt_text and primary_srt:
        srt_text = primary_srt
    if not srt_text:
        raise RuntimeError('no subtitle text available for burning')
    if '-->' not in srt_text:
        raise RuntimeError('subtitle text is not valid SRT: missing timing arrows')
    open('work/subs.srt', 'w', encoding='utf-8').write(srt_text)

    dur = run('ffprobe -v error -show_entries format=duration -of csv=p=0 ' + primary_voice).strip()
    target = float(dur) + 1.0
    n = len(scene_files)
    clip_dur = max(3.0, target / n)

    wan_files = {}
    hf_token = os.environ.get('HF_TOKEN', '')
    if hf_token and wan_prompts:
        try:
            from gradio_client import Client, handle_file
            space = os.environ.get('WAN_SPACE', 'OpenKing/wan2-video-generation')
            client = Client(space, hf_token=hf_token)
            for i, prompt in enumerate(wan_prompts[:n]):
                if not prompt:
                    continue
                try:
                    result = client.predict(prompt=prompt, image=handle_file(scene_files[i]), api_name='/predict')
                    path = None
                    if isinstance(result, str):
                        path = result
                    elif isinstance(result, (list, tuple)) and result and isinstance(result[0], str):
                        path = result[0]
                    if path and os.path.exists(path):
                        wan_files[i] = path
                        print('WAN video ok for scene', i + 1)
                except Exception as e2:
                    print('WAN clip failed for scene', i + 1, ':', str(e2)[:300])
        except Exception as e:
            print('WAN unavailable, using image animation fallback:', str(e)[:300])

    for i, img in enumerate(scene_files):
        out = 'work/clip_%d.mp4' % (i + 1)
        if i in wan_files:
            run('ffmpeg -y -i "%s" -vf "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=25" -an -c:v libx264 -preset slow -crf 18 -pix_fmt yuv420p -t %s "%s"' % (wan_files[i], clip_dur, out))
        else:
            frames = int(clip_dur * 25)
            run('ffmpeg -y -loop 1 -i "%s" -vf "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,zoompan=z=min(zoom+0.0015\\,1.2):x=iw/2-(iw/zoom/2):y=ih/2-(ih/zoom/2):d=%d:s=1080x1920:fps=25" -t %s -c:v libx264 -preset slow -crf 18 -pix_fmt yuv420p -an "%s"' % (img, frames, clip_dur, out))
        print('clip', i + 1, 'rendered')

    with open('work/list.txt', 'w') as f:
        for i in range(1, len(scene_files) + 1):
            f.write("file 'clip_%d.mp4'\n" % i)
    run('ffmpeg -y -f concat -safe 0 -i work/list.txt -c copy work/visual.mp4')

    music_url = os.environ.get('MUSIC_URL', '').strip()
    if music_url:
        try:
            m = requests.get(music_url, timeout=180)
            m.raise_for_status()
            open('work/music.audio', 'wb').write(m.content)
            run('ffmpeg -y -i %s -af "apad" -t %s -c:a pcm_s16le work/final_audio.wav' % ('work/music.audio', target * 2))
            run('ffmpeg -y -i %s -i work/final_audio.wav -filter_complex "[0:a]apad[a0];[1:a]volume=0.18,apad[a1];[a0][a1]amix=inputs=2:duration=longest:dropout_transition=0[aout]" -map "[aout]" -t %s -c:a pcm_s16le work/final_audio2.wav' % (primary_voice, target))
            os.replace('work/final_audio2.wav', 'work/final_audio.wav')
        except Exception as e:
            print('music unavailable, using voiceover only:', str(e)[:200])
            run('ffmpeg -y -i %s -af "apad" -t %s -c:a pcm_s16le work/final_audio.wav' % (primary_voice, target))
    else:
        run('ffmpeg -y -i %s -af "apad" -t %s -c:a pcm_s16le work/final_audio.wav' % (primary_voice, target))

    run('ffmpeg -y -i work/visual.mp4 -i work/final_audio.wav -vf "subtitles=work/subs.srt:force_style=FontName=DejaVu Sans,FontSize=13,OutlineColour=&H80000000,BorderStyle=3" -map 0:v -map 1:a -c:v libx264 -preset slow -crf 18 -pix_fmt yuv420p -c:a aac -b:a 192k -shortest -movflags +faststart work/final.mp4')

    if not os.path.exists('work/final.mp4') or os.path.getsize('work/final.mp4') < 500000:
        raise RuntimeError('final video missing or too small')
    vinfo = json.loads(run('ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,width,height -of json work/final.mp4'))
    v = vinfo['streams'][0]
    if v['codec_name'] != 'h264' or int(v['width']) != 1080 or int(v['height']) != 1920:
        raise RuntimeError('unexpected output video: ' + json.dumps(v))
    ainfo = json.loads(run('ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of json work/final.mp4'))
    if not ainfo.get('streams'):
        raise RuntimeError('output video has no audio stream')
    print('final video verified: h264 1080x1920 with audio')

    up = os.environ.get('UPLOAD_URL', '')
    if not up:
        raise RuntimeError('missing Drive upload URL')
    with open('work/final.mp4', 'rb') as f:
        r = requests.put(up, data=f, headers={'Content-Type': 'video/mp4'}, timeout=600)
    if r.status_code not in (200, 201):
        raise RuntimeError('Drive upload failed: HTTP ' + str(r.status_code))
    print('Drive upload complete')

def main():
    test_mode = os.environ.get('TEST_MODE', 'false') == 'true'
    os.makedirs('work', exist_ok=True)
    if test_mode:
        run('ffmpeg -y -f lavfi -i testsrc2=size=720x1280:rate=24:duration=3 -pix_fmt yuv420p work/test.mp4')
        run('ffprobe -v error -show_entries format=duration -of csv=p=0 work/test.mp4')
        print('TEST MODE OK: synthetic media pipeline validated. This does NOT validate real-media editing.')
        return
    try:
        process()
        send_callback('success')
    except Exception as e:
        print('PRODUCTION ERROR:', str(e)[:1500])
        send_callback('failure', str(e)[:1000])
        sys.exit(1)

if __name__ == '__main__':
    main()
