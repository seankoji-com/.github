import unittest
import sys
from pathlib import Path
from copy import deepcopy
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from manual_gate import APP, NAME, Hold, execute, prepare
import manual_gate as manual
sys.path.pop(0)


class Fake:
    def __init__(self):
        self.rows = {i: dict(id=i, head_sha=c*40, name=NAME, app=dict(id=APP),
                             status="in_progress", conclusion=None) for i,c in [(1,"a"),(2,"b")]}
        self.writes = []
        self.current = dict(pr=20, repo=101, author=57, human=True, reviews=["approved"],
                            open=[20], base="c"*40, attempt=1, drill="success", auto=False)
        self.current.update(number=20,verified=True,repo_auto=False,draft=False,
                            head="b"*40,merge="a"*40,parents=["c"*40,"b"*40],
                            steps=["unit:success","replay:success","failure-drill:success"],
                            evaluated={"a"*40:"success","b"*40:"success"})
        self.manifest = dict(binding=dict(run=123, actor=57, operator=33, workflow="d"*40,
                             event="pull_request_target",actor_type="User",operator_type="User",
                             caller="c"*40,repo=101,pr=20,number=20),
                             evidence=deepcopy(self.current), publish_attempt=3, deadline=50,
                             merge="a"*40, head="b"*40, merge_check=1, head_check=2)
        self.context = dict(binding=deepcopy(self.manifest["binding"]), attempt=3)
        self.failure = None
        self.extra = []

    def evidence(self):
        return self.current

    def all_checks(self, ref, page):
        rows = self.extra+[r for r in self.rows.values() if r["head_sha"]==ref]
        return dict(total_count=len(rows), check_runs=rows[(page-1)*100:page*100])

    def get_check(self, ident):
        return deepcopy(self.rows[ident])

    def patch(self, ident, result):
        self.writes.append((ident,result))
        row = self.rows[ident]
        row.update(status="completed", conclusion=result)
        if self.failure:
            return self.failure(ident,result,row)
        return 200,row

    def run(self):
        return execute(self,self.manifest,self.context,lambda:10)


class Tests(unittest.TestCase):
    def test_revoke_read_before_write(self):
        for change in [dict(id=7),dict(app=dict(id=8)),dict(name="other"),dict(head_sha="e"*40)]:
            f = Fake()
            f.context["attempt"] = 4
            f.rows[2].update(change)
            self.assertEqual(f.run(),"quarantine")
            self.assertEqual(f.writes,[(1,"failure")])

    def test_revoke_final_readback(self):
        f = Fake()
        f.context["attempt"] = 4
        def drift(i,result,row):
            if i == 1:
                f.rows[2]["conclusion"] = "success"
            return 200,row
        f.failure = drift
        self.assertEqual(f.run(),"quarantine")
        self.assertEqual(f.writes,[(2,"failure"),(1,"failure")])

    def test_deadline_and_clock(self):
        for operation,attempt in [(prepare,2),(execute,3)]:
            for now in (True,None,-1,50,51):
                f = Fake()
                f.context["attempt"] = attempt
                if attempt == 2:
                    f.rows.pop(1)
                with self.assertRaises(Hold):
                    operation(f,f.manifest,f.context,lambda:now)
                self.assertFalse(f.writes)

    def test_ambiguous_inventory(self):
        for fault in ("case","app","count","duplicate","short","overlong","limit"):
            f = Fake()
            f.extra = [dict(id=30+i,name="ci") for i in range(100)]
            original = f.all_checks
            def corrupt(ref,page):
                data = original(ref,page)
                rows = data["check_runs"]
                if fault=="case": f.extra[0]["name"] = NAME.upper()
                if fault=="app": f.rows[1]["app"]["id"] = 42
                if fault=="count" and page==2: data["total_count"] += 1
                if fault=="duplicate": f.extra[0]["id"] = 1
                if fault=="short": rows.pop()
                if fault=="overlong": rows.append(dict(id=700,name="ci"))
                if fault=="limit": data["total_count"] = 10001
                return data
            f.all_checks = corrupt
            with self.assertRaises(Hold):
                f.run()
            self.assertFalse(f.writes)

    def test_second_write_drift(self):
        for fail in [False,True]:
            f = Fake()
            def drift(i,result,row):
                if i==2 and result=="success":
                    f.current["auto"] = True
                if fail and result=="failure":
                    raise TimeoutError
                return 200,row
            f.failure = drift
            self.assertEqual(f.run(),"quarantine-incomplete" if fail else "quarantine-revoked")
            self.assertEqual(f.writes,[(1,"success"),(2,"success"),(2,"failure"),(1,"failure")])

    def test_operator_and_prepare_binding(self):
        f = Fake()
        f.context.update(attempt=4)
        f.context["binding"]["operator"] = 777
        with self.assertRaises(Hold):
            f.run()
        self.assertFalse(f.writes)
        for field,value in [("head","bad"),("publish_attempt",3.0),("publish_attempt",2)]:
            f = Fake()
            f.context["attempt"] = 2
            f.manifest[field] = value
            with self.assertRaises(Hold):
                prepare(f,f.manifest,f.context,lambda:10)
            with self.assertRaises(Hold):
                f.run()
            self.assertFalse(f.writes)
        f = Fake()
        f.context["attempt"] = 2
        row = f.rows.pop(1)
        f.create_pending = lambda ref: (201,dict(row,id=2))
        with self.assertRaises(Hold):
            prepare(f,f.manifest,f.context,lambda:10)

    def test_unsafe_even_if_pinned(self):
        for key,value in dict(human=False,verified=False,auto=True,repo_auto=True,
                              open=[20,21],draft=True,reviews=[],drill="skipped",
                              steps=[],evaluated={},parents=[]).items():
            f = Fake()
            f.current[key] = value
            f.manifest["evidence"] = deepcopy(f.current)
            with self.assertRaises(Hold):
                f.run()
            self.assertFalse(f.writes)

    def test_prepare(self):
        for code in [201,200,500,None]:
            f = Fake()
            f.context["attempt"] = 2
            row = f.rows.pop(1)
            del f.manifest["merge_check"]
            def pending(ref):
                f.writes.append((ref,"pending"))
                f.rows[1] = row
                if code is None:
                    raise TimeoutError
                return code,row
            f.create_pending = pending
            if code == 201:
                self.assertEqual(prepare(f,f.manifest,f.context,lambda:10),1)
            else:
                with self.assertRaises((Hold,TimeoutError)):
                    prepare(f,f.manifest,f.context,lambda:10)
            with self.assertRaises(Hold):
                prepare(f,f.manifest,f.context,lambda:10)
            self.assertEqual(f.writes,[(f.manifest["merge"],"pending")])

    def test_success_then_revoke_stale(self):
        f = Fake()
        self.assertEqual(f.run(),"manual-verification-required")
        self.assertEqual(f.writes,[(1,"success"),(2,"success")])
        f.current.clear()
        f.context["attempt"] = 4
        self.assertEqual(f.run(),"revoked")
        self.assertEqual(f.writes[-2:],[(2,"failure"),(1,"failure")])

    def test_drift(self):
        for key in Fake().current:
            f = Fake()
            del f.current[key]
            with self.assertRaises(Hold):
                f.run()
            self.assertFalse(f.writes)
        for key in Fake().context["binding"]:
            f = Fake()
            f.context["binding"][key] = None
            with self.assertRaises(Hold):
                f.run()
            self.assertFalse(f.writes)

    def test_interleaving(self):
        f = Fake()
        def mutate(i,result,row):
            f.current["auto"] = True
            return 200,row
        f.failure = mutate
        self.assertEqual(f.run(),"quarantine-revoked")
        self.assertNotIn((2,"success"),f.writes)
        self.assertEqual(f.writes[-2:],[(2,"failure"),(1,"failure")])

    def test_ambiguous(self):
        for ident in [1,2]:
            for code in [None,201,202,422,500]:
                f = Fake()
                def lose(i,result,row):
                    if i==ident and result=="success":
                        if code is None:
                            raise TimeoutError
                        return code,row
                    return 200,row
                f.failure = lose
                self.assertEqual(f.run(),"quarantine-revoked")
                self.assertEqual(f.writes.count((ident,"success")),1)
                self.assertEqual(f.writes[-2:],[(2,"failure"),(1,"failure")])

    def test_revoke_attempt_bounds(self):
        for n in [1,2,4,5,6,7,8,9,True]:
            f = Fake()
            f.context["attempt"] = n
            if 4<=n<=8:
                self.assertEqual(f.run(),"revoked")
                self.assertEqual(f.writes,[(2,"failure"),(1,"failure")])
            else:
                with self.assertRaises(Hold):
                    f.run()
                self.assertFalse(f.writes)

    def test_revoke_continues_after_loss(self):
        f = Fake()
        f.context["attempt"] = 4
        def fail(i,result,row):
            if i==2:
                raise TimeoutError
            return 200,row
        f.failure = fail
        self.assertEqual(f.run(),"quarantine")
        self.assertEqual(f.writes,[(2,"failure"),(1,"failure")])

    def test_full_inventory(self):
        f = Fake()
        f.extra = [dict(id=30+i,name="ci") for i in range(100)]
        self.assertEqual(f.run(),"manual-verification-required")
        f = Fake()
        f.extra = [dict(id=30+i,name="ci") for i in range(100)]+[dict(id=501,name=NAME)]
        with self.assertRaises(Hold):
            f.run()
        self.assertFalse(f.writes)


class EvaluatorTests(unittest.TestCase):
    def test_restored_auto_merge_blocks_fresh_preparation(self):
        f = Fake()
        f.context["attempt"] = 3
        f.manifest["publish_attempt"] = 4
        del f.manifest["merge_check"]
        f.rows.pop(1)
        f.current["repo_auto"] = True
        f.manifest["evidence"] = deepcopy(f.current)
        f.create_pending = lambda ref: self.fail("unexpected pending write")
        with self.assertRaises(Hold):
            prepare(f, f.manifest, f.context, lambda:10)
        self.assertFalse(f.writes)

    def test_exact_issue_history(self):
        events = [dict(id=k, event=v) for k,v in manual.EXPECTED_HISTORY.items()]
        manual.verify_history(events[::-1])
        for changed in (events[:-1], events + [dict(id=9,event="mentioned")],
                        events[:-1] + [events[0]], events[:-1] + [dict(events[-1],id=9)],
                        events[:-1] + [dict(events[-1],event="closed")]):
            with self.assertRaises(Hold):
                manual.verify_history(changed)
        self.assertIn(":3:", manual.RECEIPT)

    def test_context_read_retry_budget(self):
        from unittest.mock import patch
        api = manual.Repository("", None, {})
        for error, count in [(TimeoutError(),2),(manual.RetryRead(5),2),(Hold(),1)]:
            with patch.object(api,"get",side_effect=error) as get, patch.object(manual.time,"sleep") as sleep:
                with self.assertRaises(type(error)):
                    api.read_attempt(1)
                self.assertEqual(get.call_count,count)
                self.assertEqual(sleep.call_count,count-1)
                if isinstance(error,manual.RetryRead):
                    sleep.assert_called_once_with(5)

    def test_entrypoint(self):
        from unittest.mock import patch
        from contextlib import redirect_stdout
        import io
        cases = {"early": "Held before writes", "lost": "Write outcome unknown",
                 "partial": "Both failures confirmed", "failed": "Revocation incomplete",
                 "revoke": "Revocation incomplete", "prepared": "prepared check 1"}
        for fault, message in cases.items():
            with self.subTest(fault=fault):
                f = Fake()
                f.write_attempted = False
                f.manifest["publish_attempt"] = 4
                f.context["attempt"] = 3 if fault in ("lost","prepared") else 5 if fault == "revoke" else 4
                context = f.context
                f.context = lambda env: context
                if fault == "early":
                    f.current["auto"] = True
                if context["attempt"] == 3:
                    del f.manifest["merge_check"]
                    row = f.rows.pop(1)
                    def create(ref):
                        f.write_attempted = True
                        f.rows[1] = row
                        if fault == "lost":
                            raise TimeoutError("sensitive")
                        return 201,row
                    f.create_pending = create
                def fail(i,result,row):
                    f.write_attempted = True
                    if result == "success" or fault in ("failed","revoke"):
                        raise TimeoutError("sensitive")
                    return 200,row
                f.failure = fail
                output = io.StringIO()
                with patch.object(manual,"configure",return_value=(f,f.manifest,{})), \
                     patch.object(manual.time,"time",return_value=10), redirect_stdout(output):
                    if fault == "prepared":
                        manual.main()
                        self.assertIn(message,output.getvalue())
                    else:
                        with self.assertRaises(SystemExit) as stopped:
                            manual.main()
                        self.assertIn(message,str(stopped.exception))
                        self.assertNotIn("sensitive",str(stopped.exception))
                        self.assertFalse(output.getvalue())

    def test_receipt_binding(self):
        api = manual.Repository("", None, {})
        api.request = lambda method, path, body: (201, body)
        _, row = api.create_pending(manual.MERGE)
        row.update(id=42, app=dict(id=APP), conclusion=None)
        manual.check_row(row, manual.MERGE, 42, None)
        row["external_id"] = "other"
        with self.assertRaises(Hold):
            manual.check_row(row, manual.MERGE, 42, None)
        with self.assertRaises(Hold):
            api.create_pending(manual.HEAD)

    def test_transport_rejects_redirects_and_lost_receipts(self):
        from unittest.mock import patch
        api = manual.Repository("", None, {})
        for code in (301, 307, 201, 422, 500, 200):
            with patch.object(manual.http.client, "HTTPSConnection") as connect:
                conn = connect.return_value
                response = conn.getresponse.return_value.__enter__.return_value
                response.status = code
                response.read.return_value = b'{"id":1,"id":2}'
                with self.assertRaises(Hold):
                    api.patch(42,"failure")
                conn.request.assert_called_once()
                conn.close.assert_called_once()

    def test_run_binding(self):
        for fault in ("none", "other", "original", "status", "stale", "event", "actor", "merge",
                      "previous", "old_manifest", "consumed", "late"):
            with self.subTest(fault=fault):
                user = dict(id=11, type="User", login="operator")
                repo = dict(id=manual.REPO_ID)
                run = dict(id=manual.RUN, run_attempt=3, status="in_progress", repository=repo,
                           head_repository=repo, path=manual.CALLER, head_sha=manual.HEAD,
                           actor=user, triggering_actor=user, event="pull_request_target")
                original = deepcopy(run)
                original["run_attempt"] = 1
                manifest = dict(head=manual.HEAD, merge=manual.MERGE, head_check=155489977414, deadline=50,
                                publish_attempt=4, binding=dict(run=manual.RUN, repo=manual.REPO_ID,
                                pr=manual.PR_ID, number=20, event="pull_request_target", workflow="d"*40,
                                caller=manual.BASE, actor=11, operator=11, actor_type="User", operator_type="User"))
                env = dict(GITHUB_RUN_ATTEMPT="3", INPUT_HEAD=manual.HEAD, GITHUB_WORKFLOW_SHA=manual.BASE,
                           GITHUB_ACTOR_ID="11", GITHUB_TRIGGERING_ACTOR="operator", JOB_WORKFLOW_SHA="d"*40)
                api = manual.Repository("", None, manifest)
                previous = dict(run,run_attempt=2,status="completed",conclusion="failure")
                api.get = lambda path: {1:original,2:previous}.get(int(path.split("/")[-1]),run)
                if fault == "previous": previous["conclusion"] = "success"
                if fault == "old_manifest": manifest["publish_attempt"] = 3
                if fault == "consumed": env["GITHUB_RUN_ATTEMPT"] = "2"
                if fault == "late": env["GITHUB_RUN_ATTEMPT"] = "9"
                if fault == "other": run["triggering_actor"] = dict(user,id=12)
                if fault == "original": original["actor"]["id"] = 12
                if fault == "status": run["status"] = "completed"
                if fault == "stale": run["head_sha"] = "c"*40
                if fault == "event": run["event"] = "push"
                if fault == "actor": env["GITHUB_ACTOR_ID"] = "12"
                if fault == "merge": manifest["merge"] = "e"*40
                if fault == "none":
                    manual.authenticate(manifest, api.context(env))
                else:
                    with self.assertRaises(Hold):
                        manual.authenticate(manifest, api.context(env))

    def test_drill_binding(self):
        from manual_gate import drill_evidence, DRILL_STEPS
        for fault in ("none","duplicate","missing","skipped","stale","fork","wrong-job",
                      "ambiguous","order","failed","wrong-event","attempt"):
            with self.subTest(fault=fault):
                run = dict(id=5, workflow_id=6, run_attempt=1, check_suite_id=7,
                           event="pull_request", path=".github/workflows/test.yml",
                           head_sha="b"*40, repository=dict(id=101), head_repository=dict(id=101),
                           status="completed", conclusion="success")
                expected = dict(id=5, workflow_id=6, run_attempt=1, check_suite_id=7,
                                repo=101, head="b"*40, job=9)
                steps = [dict(name=name,number=n,status="completed",conclusion="success")
                         for n,name in enumerate(DRILL_STEPS,1)]
                job = dict(name="drill",id=9,run_id=5,run_attempt=1,head_sha="b"*40,
                           steps=steps,status="completed",conclusion="success")
                jobs = [job,dict(name=NAME)]
                if fault == "duplicate": steps.append(steps[0])
                if fault == "missing": steps.pop()
                if fault == "skipped": steps[1]["conclusion"] = "skipped"
                if fault == "stale": run["head_sha"] = "c"*40
                if fault == "fork": run["head_repository"]["id"] = 102
                if fault == "wrong-job": job["id"] = 10
                if fault == "ambiguous": jobs.append(dict(job,name="DRILL"))
                if fault == "order": steps[2]["number"] = 1
                if fault == "failed": run["conclusion"] = "failure"
                if fault == "wrong-event": run["event"] = "push"
                if fault == "attempt": job["run_attempt"] = True
                if fault == "none":
                    self.assertEqual(drill_evidence(run,jobs,expected)["drill"],"success")
                else:
                    with self.assertRaises(Hold):
                        drill_evidence(run,jobs,expected)

    def test_real_evaluator(self):
        from manual_gate import evaluated_evidence
        import importlib.util
        from pathlib import Path
        import sys
        scripts = next(root / "scripts" for root in Path(__file__).resolve().parents
                       if (root / "scripts" / "pr-gatekeeper.py").is_file())
        sys.path.insert(0, str(scripts))
        try:
            spec = importlib.util.spec_from_file_location("gate", scripts / "pr-gatekeeper.py")
            gate = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(gate)
        finally:
            sys.path.pop(0)
        head, merge = "b"*40, "a"*40
        for fault in ("none","stale","missing","failed","waiting","truncated","suite","rejected","status"):
            with self.subTest(fault=fault):
                reviews = [dict(id=1,user=dict(id=gate.PERSONA_USER_ID,type="Bot"),
                                commit_id=head,submitted_at="2026-01-01T00:00:00Z",state="APPROVED")]
                inv = {ref: ([],dict(total_count=0,statuses=[]),[]) for ref in (head,merge)}
                run = dict(id=12,name="drill",status="completed",conclusion="success")
                if fault != "missing": inv[head][0].append(run)
                if fault == "stale": reviews[0]["commit_id"] = merge
                if fault == "rejected": reviews.append(dict(reviews[0],id=2,state="CHANGES_REQUESTED"))
                if fault == "failed": run["conclusion"] = "failure"
                if fault == "waiting": inv[merge][0].append(dict(run,status="queued"))
                if fault == "suite": inv[merge][2].append(dict(id=8,latest_check_runs_count=1,status="queued"))
                if fault == "truncated": inv[head][1]["total_count"] = 1
                if fault == "status": inv[merge][1].update(total_count=1,statuses=[dict(state="failure")])
                if fault == "none":
                    result = evaluated_evidence(gate,head,merge,reviews,inv)
                    self.assertEqual(result["evaluated"],{head:"success",merge:"success"})
                else:
                    with self.assertRaises(Hold):
                        evaluated_evidence(gate,head,merge,reviews,inv)


if __name__=="__main__":
    unittest.main()
