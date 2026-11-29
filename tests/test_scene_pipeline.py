import io
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
import re
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
import time
import types
import unittest
from unittest.mock import patch
from urllib.request import build_opener, ProxyHandler, Request
import wave
import zipfile

from PIL import Image

import production
import providers
import server
import editorial
import motion

REAL_REQUEST = providers.request


def pair(s):
    return {"zh":s,"en":s}


def manuscript(i, sources=()):
    return {"title":pair(f"Scene {i}"),"video_prompt":f"Shot {i} moves","clean_warnings":[],
            "lines":[{"role":"旁白","sources":list(sources),"zh":f"看第{i}颗星。","en":f"Find star {i}.",
                      "direction":pair("gently")}],
            "spots":[{"box":[.1,.2,.3,.4],"label":pair("星星"),"explain":pair(f"Star {i}")}]}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(TemporaryDirectory()))/"abc123abc123"
        self.profile = {"title":"星星","characters":[{"name":"小熊","features":"蓝帽子"}],"style":"色块","education":"观察"}
        self.calls = Counter()
        self.started = {name:Event() for name in ("plan2","image1","voice1","video1","video2")}
        self.overlap = False
        self.interrupt = False
        self.fail_frame = 0
        self.writers = None
        self.submissions = []
        self.references = {}
        self.query_order = []
        stack.enter_context(patch.object(providers,"request",side_effect=AssertionError("网络必须由测试替身接管")))
        stack.enter_context(patch.object(providers,"ask",side_effect=self.ask))
        stack.enter_context(patch.object(providers,"illustrate",side_effect=self.illustrate))
        stack.enter_context(patch.object(providers,"voice",side_effect=self.voice))
        stack.enter_context(patch.object(providers,"start_video",side_effect=self.start_video))
        stack.enter_context(patch.object(providers,"query_video",side_effect=self.query_video))
        self.clip = Path(self.root.parent/"fixture.mp4")
        providers.run_binary(["ffmpeg","-nostdin","-loglevel","error","-f","lavfi","-i","color=c=blue:s=64x36:r=12",
                              "-t","0.5","-c:v","libx264","-pix_fmt","yuv420p",str(self.clip)],check=True,timeout=30)
        stack.enter_context(patch.object(providers,"fetch_media",return_value=self.clip.read_bytes()))

    def ask(self,task,ctx,images,tokens):
        if "创作设定" in ctx:
            self.calls["outline"] += 1
            return {"profile":self.profile,"scenes":[{"title":f"第{i}幕","summary":f"发生事件{i}"} for i in range(1,7)]}
        if "当前幕" in ctx:
            i = int(ctx["当前幕"].split("-")[-1])
            self.calls["plan",i] += 1
            if self.writers:
                self.writers.wait(10)
            if self.overlap and i==2:
                self.started["plan2"].set()
                for stage in ("image1","voice1","video1"):
                    self.assertTrue(self.started[stage].wait(10),stage)
            return {"environment":f"地点{i}","shot":f"镜头{i}","visible_characters":[{"name":"小熊","staging":"向前看"}],
                    "props":["一颗星"],"script":manuscript(i)}
        if "候选物品" in ctx:
            self.assertEqual(len(images),1)
            return {"spots":[{**ctx["候选物品"][0],"box":[.5,.2,.7,.4]}]}
        if "page" in ctx:
            boxes = [[0,0,.5,1],[.5,0,1,1]] if ctx["page"]==1 else [[0,0,1,1]]
            return {"panels":[{"title":f"分镜{i}","summary":"发现星星","box":b} for i,b in enumerate(boxes,1)],"regions":[]}
        if "pairs" in ctx:
            return {"pairs":[{"page":2,"joins":[{"previous":2,"current":1}]}]}
        if "全书资料" in ctx:
            return self.profile
        if "文字" in ctx:
            return {"changes":[]}
        if "当前场景" in ctx:
            i = int(ctx["当前场景"]["id"][-1])
            self.calls["pdfplan",i] += 1
            if self.writers:
                self.writers.wait(10)
            self.assertEqual(len(images),1)
            return {**manuscript(i),"clean_instruction":"保留星星轮廓和底色"}
        if "全书" in ctx:
            ids=[s["id"] for s in ctx["全书"]]
            qa={"question":pair("看到什么？"),"hint":pair("看一看"),"evidence":ids}
            return {"observation":{"scene":ids[0],"spot":"h1",**qa},
                    "faq":[{**qa,"reply":pair("看见星星")}],
                    "quiz":[{**qa,"mode":mode,"explain":pair("星星"),"options":[pair(s) for s in "ABC"],
                             "answer":[0,1,2] if mode=="order" else 0} for mode in
                            ["choice","order","choice","choice","choice","open"]]}
        raise AssertionError(list(ctx))

    def illustrate(self,prompt):
        i=int(re.search(r"地点(\d+)",prompt)[1])
        self.calls["image",i] += 1
        if i==self.fail_frame:
            raise RuntimeError("模拟生图暂时不可用")
        if self.overlap and i==1:
            self.started["image1"].set()
            for stage in ("plan2","voice1"):
                self.assertTrue(self.started[stage].wait(10),stage)
        return Image.new("RGB",(160,90),(i*32,45,125))

    def voice(self,text,direction,lang,model,tone):
        self.calls["voice",text,lang] += 1
        if self.overlap and text=="看第1颗星。":
            self.started["voice1"].set()
            self.assertTrue(self.started["video1"].wait(10),"视频必须在第一幕语音返回前启动")
        with io.BytesIO() as stream:
            with wave.open(stream,"wb") as wav:
                wav.setparams((1,2,8000,0,"NONE","not compressed"))
                wav.writeframes(bytes(6400 if lang=="zh" else 9600))
            return stream.getvalue()

    def start_video(self,picture,prompt,seconds,auth,*,references=None,receipt=None):
        i=int(re.search(r"Shot (\d+)",prompt)[1])
        self.assertEqual(auth,"h3")
        self.assertTrue(4 <= seconds <= 15)
        if self.overlap:
            self.assertLess(abs(picture.getpixel((640,360))[0] - i*32),4)
        self.submissions.append(i)
        if references is not None:
            self.references[i] = references
        if i==1:
            self.started["video1"].set()
        return str(i)

    def query_video(self,task,auth):
        i=int(task)
        if self.interrupt and i==1:
            self.interrupt=False
            raise RuntimeError("模拟已提交后的查询中断")
        if self.overlap and i==1:
            self.assertTrue(self.started["video2"].wait(10),"须允许第二幕先完成")
        self.query_order.append(i)
        if i==2:
            self.started["video2"].set()
        return {"status":"succeeded","video_url":"mock://fixture"}

    def new_book(self,kind="text"):
        brief = dict(theme="星星",characters="小熊",setting="森林",education="观察") if kind=="text" else None
        settings = production.creation_settings(kind,"both",{},brief)
        return production.initialize(self.root,"离线测试",settings)

    def build(self):
        book=production.read(self.root)
        production.make(self.root,book,"build","","",lambda msg:None)
        return production.read(self.root)

    def test_streamed_book_with_out_of_order_video_and_real_subtitle_timing(self):
        self.overlap=True
        self.writers=Barrier(6)
        with patch.object(server,"StudioRSI"), server.LocalServer(("127.0.0.1",0),server.Handler) as http:
            http.studio = server.Studio(self.root.parent)
            thread = Thread(target=http.serve_forever,daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{http.server_port}"
                client = build_opener(ProxyHandler({}))
                form = {"brief":dict(theme="星星",characters="小熊",setting="森林",education="观察"),
                        "language":"both","voices":{}}
                req = Request(url+"/api/stories",json.dumps(form).encode(),{"Content-Type":"application/json"})
                with client.open(req,timeout=5) as response:
                    self.root = self.root.parent/json.load(response)["id"]
                project = url+"/api/projects/"+self.root.name
                deadline=time.monotonic()+90
                while time.monotonic()<deadline:
                    with client.open(project+"/job",timeout=5) as response:
                        status=json.load(response)
                    if status["state"] != "running":
                        break
                    time.sleep(.08)
                self.assertEqual(status["state"],"done",status)
                with client.open(project,timeout=5) as response:
                    book=json.load(response)
                with client.open(url+"/media/"+self.root.name+"/editions/"+book["edition"]["id"]+"/index.html",timeout=5) as response:
                    self.assertIn(b'id="scene-title"',response.read())
            finally:
                http.shutdown()
                thread.join()
        self.assertLess(self.query_order.index(2),self.query_order.index(1))
        self.assertEqual(sorted(self.submissions),list(range(1,7)))
        dest=self.root/"editions"/book["edition"]["id"]
        edition=json.loads((dest/"book.js").read_text("utf8").removeprefix("window.EDITION = ").strip().removesuffix(";"))
        self.assertEqual([s["id"] for s in edition["scenes"]],[f"story-{i}" for i in range(1,7)])
        for scene in edition["scenes"]:
            self.assertTrue((dest/"assets"/scene["video"]).is_file())
            self.assertEqual(scene["script"]["spots"][0]["box"],[.5,.2,.7,.4])
            self.assertEqual(scene["audio"]["zh"]["cues"][0]["end"],.4)
            self.assertEqual(scene["audio"]["en"]["cues"][0]["end"],.6)
        self.assertIn("00:00:00.620 --> 00:00:01.020",(dest/"zh.vtt").read_text("utf8"))
        self.assertIn("00:00:00.820 --> 00:00:01.420",(dest/"en.vtt").read_text("utf8"))
        self.assertEqual(len(edition["activities"]["quiz"]),6)
        with zipfile.ZipFile(dest.with_suffix(".zip")) as bundle:
            files=set(bundle.namelist())
            self.assertEqual({p for p in files if p.endswith(".mp4")},{"assets/"+s["video"] for s in edition["scenes"]})
            for s in edition["scenes"]:
                for lang in ("zh","en"):
                    track=s["audio"][lang]
                    self.assertIn("assets/"+track["file"],files)
                    self.assertIn("assets/"+track["spots"]["h1"],files)
        for s in edition["scenes"]:
            clip=dest/"assets"/s["video"]
            probe=providers.run_binary(["ffprobe","-v","error","-show_entries","stream=codec_type","-of","csv=p=0",str(clip)],
                                       capture_output=True,check=True)
            self.assertEqual(probe.stdout.strip(),b"video")
        self.assertTrue((self.root/"source.pdf").is_file())

    def test_resume_after_accepted_video_uses_same_receipt(self):
        self.new_book()
        self.interrupt=True
        with self.assertRaisesRegex(RuntimeError,"查询中断"):
            self.build()
        partial=production.read(self.root)
        self.assertEqual(partial["scenes"][0]["task"]["state"],"pending")
        self.assertTrue(partial["proof_edition"]["proof"])
        calls=self.calls.copy()
        book=self.build()
        self.assertEqual(self.calls,calls)
        self.assertEqual(sorted(self.submissions),list(range(1,7)))
        self.assertEqual(book["edition"]["animated"],6)

    def test_lost_receipt_only_pauses_that_scene_then_recovers_without_resubmitting(self):
        self.new_book()
        def interrupt_one(picture,prompt,seconds,auth,**options):
            task = self.start_video(picture,prompt,seconds,auth,**options)
            if task=="1":
                raise RuntimeError("curl 56")
            return task
        with patch.object(providers,"start_video",side_effect=interrupt_one):
            with self.assertRaisesRegex(RuntimeError,"回执中断"):
                self.build()
        book=production.read(self.root)
        scene=book["scenes"][0]
        self.assertEqual(scene["task"]["state"],"submitting")
        self.assertTrue(all(s.get("video") for s in book["scenes"][1:]))
        with self.assertRaisesRegex(RuntimeError,"回执中断"):
            self.build()
        self.assertEqual(sorted(self.submissions),list(range(1,7)))
        attempt=scene["task"]["attempt"]
        providers.save_json(self.root/"cache"/f"receipt-{attempt}.json",{"task_id":"1"})
        self.assertEqual(self.build()["edition"]["animated"],6)
        self.assertEqual(sorted(self.submissions),list(range(1,7)))

    def test_moderated_and_quota_limited_scenes_publish_with_local_camera(self):
        self.new_book()
        second_submitted=Event()
        def submit(picture,prompt,seconds,auth,**options):
            task=self.start_video(picture,prompt,seconds,auth,**options)
            if task=="2":
                second_submitted.set()
            if task=="1":
                self.assertTrue(second_submitted.wait(10))
                raise providers.ProviderRejected("Token Plan (2056)","2056")
            return task
        def poll(task,auth):
            if task=="2":
                return {"status":"failed","error":{"code":1027,"message":"output sensitive"}}
            return self.query_video(task,auth)
        with patch.object(providers,"start_video",side_effect=submit), patch.object(providers,"query_video",side_effect=poll):
            book=self.build()
        self.assertEqual(book["edition"]["animated"],6)
        fallback=[s for s in book["scenes"] if s["video_source"]["provider"]=="local"]
        self.assertIn(book["scenes"][0],fallback)
        for s in fallback:
            self.assertEqual(s["video_frame"],s["spots_frame"])
            self.assertTrue((self.root/"assets"/s["video"]).is_file())
        self.assertEqual(book["scenes"][0]["video_source"]["reason"],"quota")
        self.assertEqual(book["scenes"][1]["video_source"]["reason"],"moderation")
        self.assertEqual(book["scenes"][1]["video_source"]["cloud_task_id"],"2")
        self.assertEqual(self.build()["edition"],book["edition"])

    def test_terminal_quota_does_not_retry_429(self):
        payload=b'{"error":{"message":"Token Plan (2056)"}}\n429'
        with patch.object(providers,"request",new=REAL_REQUEST), patch.object(providers,"setting",return_value="test-key"), \
                patch.object(providers,"run_binary",return_value=CompletedProcess([],0,payload)) as send, \
                patch.object(providers.time,"sleep") as sleep:
            with self.assertRaises(providers.ProviderRejected) as rejection:
                providers.request("MiniMax","https://example.invalid",{})
        self.assertEqual(rejection.exception.code,"2056")
        send.assert_called_once()
        sleep.assert_not_called()

    def test_reload_waits_for_active_books(self):
        app=types.SimpleNamespace(guard=server.Lock(),working={self.root},updating=True)
        http=types.SimpleNamespace(studio=app,shutdown=lambda:None)
        with patch.object(server,"Thread") as restart:
            server.LocalServer.service_actions(http)
            restart.assert_not_called()
            app.working.clear()
            server.LocalServer.service_actions(http)
            server.LocalServer.service_actions(http)
            restart.assert_called_once()
            restart.return_value.start.assert_called_once()

    def test_bounded_ink_repair_rechecks_and_preserves_protected_art(self):
        book=self.new_book("pdf")
        Image.new("RGB",(160,90),"ivory").save(production.art.pagefile(self.root,1))
        book.update(pages=[{"objects":[]}],regions=[
            {"id":"r","page":1,"box":[.2,.2,.6,.35],"text":"line","kind":"narration"},
            {"id":"p","page":1,"box":[.45,.20,.49,.35],"text":"score","kind":"prop"}])
        scene={"parts":[{"page":1,"box":[0,0,1,1]}]}
        report={"remaining":[{"id":"r","reason":"一行残字","box":[.4,.22,.5,.30]}]}
        with patch.object(production.art,"clean_vector_page",return_value=Image.new("RGB",(160,90),"ivory")), \
                patch.object(production.art,"repair_crop",side_effect=lambda frame,*a:frame), \
                patch.object(production.art,"restore_print_ink",side_effect=lambda frame,mask:frame) as repair, \
                patch.object(providers,"ask",side_effect=[report,report,{"remaining":[]}]) as audit:
            production.clean(self.root,book,scene)
        self.assertEqual(audit.call_count,3)
        self.assertEqual(repair.call_count,2)
        mask=repair.call_args.args[1]
        self.assertTrue(mask.getpixel((540,180)))
        self.assertFalse(mask.getpixel((600,180)))
        self.assertFalse(mask.getpixel((360,180)))
        self.assertEqual(scene["clean_review"],[])

    def test_cross_page_repair_replaces_only_questions_three_and_four(self):
        self.new_book("pdf")
        book=self.build_fixture_for_activities()
        repair_succeeds=True
        def broken_evidence(task,ctx,images,tokens):
            if "两页分镜" in ctx:
                return {**ctx["原题"],"evidence":[s["id"] for s in ctx["两页分镜"]]} if repair_succeeds else ctx["原题"]
            result=self.ask(task,ctx,images,tokens)
            for q in result["quiz"][2:4]:
                q["evidence"]=["s1"]
            return result
        with patch.object(providers,"ask",side_effect=broken_evidence) as author:
            acts=editorial.make_activities(self.root,book)
        self.assertEqual(author.call_count,3)
        self.assertEqual([q["evidence"] for q in acts["quiz"][2:4]],[["s1","s2"]]*2)
        with patch.object(providers,"ask",side_effect=AssertionError("validated result must be cached")):
            self.assertEqual(editorial.make_activities(self.root,book),acts)
        repair_succeeds=False
        book["profile"]={**book["profile"],"title":"另一本星星"}
        with patch.object(providers,"ask",side_effect=broken_evidence):
            fallback=editorial.make_activities(self.root,book)
        for q in fallback["quiz"][2:4]:
            self.assertEqual(q["type"],"跨页阅读")
            self.assertEqual(q["evidence"],["s1","s2"])
            self.assertIn("star 2",q["explain"]["en"])

    def build_fixture_for_activities(self):
        scenes=[]
        for i in (1,2):
            sc=editorial.validate_script(manuscript(i),{"sources":[]})
            scenes.append({"id":f"s{i}","summary":f"找到第{i}颗星","title":f"星{i}",
                           "parts":[{"page":i}],"script":sc})
        return {"profile":self.profile,"scenes":scenes}

    def test_reuses_cached_h3_video_rejected_by_previous_aspect_check(self):
        self.new_book()
        frame = "wide-frame.png"
        Image.new("RGB", (1344, 768), "blue").save(self.root / "assets" / frame)
        scene = {"frame": frame, "script": manuscript(1), "planned_video_seconds": 8}
        key, _, _ = motion.render_recipe(scene, "minimax", True)
        receipt = {"provider": "minimax", "key": key, "id": "1", "state": "failed",
                   "mode": "reference", "auth": "h3", "message": motion.LEGACY_ASPECT_REJECTION}
        scene["task"] = receipt
        providers.save_json(motion.directory_record(self.root, "minimax", key), receipt)
        raw = self.root / "cache" / (key + ".mp4")
        providers.run_binary(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                              "color=blue:s=1344x768:r=12", "-t", "0.5", "-c:v", "libx264", str(raw)],
                             check=True, timeout=30)

        motion.animate(self.root, scene, "minimax", lambda message: None, lambda: None)

        self.assertEqual((scene["task"]["state"], scene["task"]["id"]), ("succeeded", "1"))
        self.assertFalse(self.submissions)
        self.assertFalse(self.query_order)
        with Image.open(self.root / "assets" / scene["video_frame"]) as picture:
            self.assertEqual(picture.size, (1280, 720))

    def test_h3_wide_output_crops_a_four_by_three_clip_to_fill_the_frame(self):
        self.new_book()
        raw = self.root / "cache" / "four-by-three.mp4"
        providers.run_binary(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                              "color=blue:s=640x480:r=12", "-t", "0.5", "-c:v", "libx264", str(raw)],
                             check=True, timeout=30)

        target = motion.normalized_film(self.root, raw, "wide-crop", fill_wide=True)
        frame = motion.extract_video_frame(self.root, target, "wide-crop")

        with Image.open(self.root / "assets" / frame) as picture:
            self.assertEqual(picture.size, (1280, 720))
            self.assertGreater(picture.getpixel((5, 360))[2], 200)
            self.assertGreater(picture.getpixel((1274, 360))[2], 200)

    def test_frames_only_and_retry_a_missing_image(self):
        book=self.new_book()
        self.fail_frame=2
        with self.assertRaisesRegex(RuntimeError,"生图暂时不可用"):
            production.make(self.root,book,"redraw","","",lambda msg:None)
        self.assertFalse(self.submissions)
        self.assertFalse(any(k[0]=="voice" for k in self.calls if isinstance(k,tuple)))
        self.assertFalse((self.root/"source.pdf").exists())
        self.fail_frame=0
        book=production.read(self.root)
        production.make(self.root,book,"redraw","","",lambda msg:None)
        self.assertTrue((self.root/"source.pdf").is_file())
        self.assertEqual([self.calls["image",i] for i in range(1,7)],[1,2,1,1,1,1])
        self.assertFalse(self.submissions)
        self.assertEqual(self.build()["edition"]["animated"],6)

    def test_parallel_writers_resolve_a_shared_visual_before_rendering(self):
        book=self.new_book()
        together=Barrier(2)
        def colliding_plans(task,ctx,images,tokens):
            result=self.ask(task,ctx,images,tokens)
            sid=ctx.get("当前幕")
            if sid in {"story-1","story-2"}:
                i=int(sid[-1])
                if self.calls["plan",i]==1:
                    together.wait(10)
                    result.update(environment="地点1",shot="镜头1")
                else:
                    self.assertTrue(any(v["shot"]=="镜头1" for v in ctx["其他已定画面设计"]))
                    result.update(environment="地点7",shot="镜头7")
            return result
        with patch.object(providers,"ask",side_effect=colliding_plans):
            production.make(self.root,book,"redraw","","",lambda msg:None)
        self.assertEqual(self.calls["plan",1]+self.calls["plan",2],3)
        self.assertEqual(len({s["visual"]["shot"] for s in book["scenes"]}),6)
        self.assertFalse(self.submissions)

    def test_pdf_split_and_spread_keep_reading_order(self):
        self.writers=Barrier(2)
        self.new_book("pdf")
        Image.new("RGB",(160,90),"red").save(self.root/"source.pdf",save_all=True,
            append_images=[Image.new("RGB",(160,90),"blue")])
        book=self.build()
        scenes=book["scenes"]
        self.assertEqual([len(s["parts"]) for s in scenes],[1,2])
        self.assertEqual(book["edition"]["scenes"],["p001-s1","p001-s2"])
        self.assertEqual(self.calls["pdfplan",1],1)
        self.assertEqual(self.calls["pdfplan",2],1)
        self.assertEqual(len(self.submissions),2)
        self.assertTrue(self.references)
        for i in self.references:
            scene = scenes[i-1]
            self.assertEqual(scene["video_source"]["ratio"],"16:9")
            self.assertEqual(scene["spots_frame"],scene["video_frame"])
            self.assertNotEqual(scene["frame"],scene["video_frame"])
            edition = self.root/"editions"/book["edition"]["id"]
            self.assertTrue((edition/"assets"/scene["video_frame"]).is_file())

    def test_empty_or_filtered_spots_keep_the_confirmed_candidates(self):
        book = self.new_book()
        frame = self.root/"assets"/"frame.png"
        Image.new("RGB",(1280,720),"blue").save(frame)
        raw = manuscript(1)
        raw["spots"] = []
        scene = {"summary":"找星星","sources":[],"frame":frame.name,
                 "script":editorial.validate_script(raw,{"sources":[]}),"spot_targets":[]}
        self.assertEqual(editorial.locate_spots(self.root,book,scene)["spots"],[])
        candidate = {"id":"h7","box":[.1,.2,.3,.4],"label":pair("星星"),"explain":pair("跟着星星找回家。")}
        scene["spot_targets"] = [candidate]
        with patch.object(providers,"ask",side_effect=[
            {"spots":[{"id":"h8","box":[.1,.1,.2,.2]}]},
            {"spots":[{"id":"h7","box":[.4,.5,.6,.7],"explain":pair("其他讲解")}]},
        ]):
            script = editorial.locate_spots(self.root,book,scene)
        self.assertEqual(script["spots"],[{**candidate,"box":[.4,.5,.6,.7]}])

    def test_unapproved_pdf_frame_only_pauses_its_own_animation(self):
        self.new_book("pdf")
        Image.new("RGB",(160,90),"green").save(self.root/"source.pdf")
        clean=production.clean
        def flag_one(root,book,scene,force=False):
            clean(root,book,scene,force)
            if scene["id"]=="p001-s1":
                scene["clean_review"]=["气泡边缘待核对"]
        with patch.object(production,"clean",side_effect=flag_one), self.assertRaisesRegex(RuntimeError,"清图复核"):
            self.build()
        self.assertEqual(self.submissions,[2])
        book=production.read(self.root)
        self.assertNotIn("edition",book)
        book["scenes"][0]["clean_approved"]=True
        production.write(self.root,book)
        self.assertEqual(self.build()["edition"]["animated"],2)
        self.assertEqual(self.submissions,[2,1])

    def test_single_scene_redraw_on_a_shared_page(self):
        self.new_book("pdf")
        Image.new("RGB",(160,90),"green").save(self.root/"source.pdf")
        book=self.build()
        before=production.read(self.root)
        shots=list(self.submissions)
        page=self.root/"pages"/"p0001.jpg"
        page_bytes=page.read_bytes()
        scene=book["scenes"][1]
        def redraw():
            production.make(self.root,book,"redraw_scene",scene["id"],"",lambda msg:None)
        with patch.object(providers,"illustrate",side_effect=RuntimeError("模拟重画失败")):
            with self.assertRaisesRegex(RuntimeError,"模拟重画失败"):
                redraw()
        self.assertEqual(before,production.read(self.root))
        with patch.object(providers,"illustrate",return_value=Image.new("RGB",(1280,720),"pink")) as draw:
            redraw()
        self.assertEqual(draw.call_count,1)
        self.assertIn(scene["summary"],draw.call_args.args[0])
        self.assertEqual(scene["frame"],scene["redrawn_frame"])
        self.assertNotEqual(scene["frame"],before["scenes"][1]["frame"])
        self.assertEqual(scene["redraw_lines"],before["scenes"][1]["script"]["lines"])
        self.assertNotIn("video",scene)
        self.assertEqual(before["scenes"][0],book["scenes"][0])
        self.assertEqual(page.read_bytes(),page_bytes)
        self.assertEqual(before["edition"],book["edition"])
        self.assertEqual(self.submissions,shots)
