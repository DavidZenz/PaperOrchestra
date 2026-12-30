"""Standard-library unit tests; fixture is synthetic, not a rendered PDF."""
import hashlib
import json
from pathlib import Path
import tempfile
import subprocess
import shutil
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'paper-orchestra/vendor'))
from orchestra_reference_identity import audit_run, library, parse_bib, crossref, openalex, AuditError
from orchestra_bibliography import validate_library, validate_generated_library, BibliographyError


def dump(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lib = self.root / "literature_agent_output"
        self.lib.mkdir()
        self.work = self.root / "content_refinement_workdir"
        self.work.mkdir()
        self.retr = self.root / "execution/reference_retrieval"
        self.retr.mkdir(parents=True)
        (self.root / "latex_writeup").mkdir()
        self.record = {
            "title": "Synthetic {A} & B", "authors": [{"name": "Ada Example"}],
            "year": 2020, "venue": "Fixture venue", "abstract":"Synthetic abstract",
            "journal": {"name":"Fixture venue","volume":"3","pages":"1-2"},
            "externalIds":{"DOI":"10.0000/fixture"},
        }
        self.mapping = {"Fixture": {"citation_key":"Fixture", "title":self.record["title"],
            "authors":["Ada Example"], "venue":"Fixture venue","year":2020,"abstract":"Synthetic abstract"}}
        self.bib = "@article{Fixture, title={Synthetic {A} \\& B}, author={Ada Example}, journal={Fixture venue}, year={2020}, volume={3}, pages={1-2}}"
        dump(self.lib/"citation_map.json",self.mapping)
        self.set_bib(self.bib)
        for stem in ["final_refined_paper","formatted_candidate_v1"]:
            (self.work/(stem+".tex")).write_text("synthetic TeX bytes")
            (self.work/(stem+".pdf")).write_bytes(b"synthetic mock PDF bytes")
        (self.root/"final_paper.pdf").write_bytes(b"synthetic mock PDF bytes")
        (self.work/"formatted_candidate_v1.aux").write_text(r"\citation{Fixture}\bibcite{Fixture}{1}\bibdata{references}")
        (self.work/"formatted_candidate_v1.bbl").write_text(r"\bibitem{Fixture}")
        self.response = {"event":"reference_response","provider":"semantic-scholar","status":200,"response":{"data":[self.record]}}
        self.selection = {"event":"reference_selected","provider":"semantic-scholar","query":self.record["title"],"score":110,"record":self.record}
        self.set_events([self.response,self.selection])

    def set_bib(self, bib):
        for p in (self.lib,self.work,self.root/"latex_writeup"):
            (p/"references.bib").write_text(bib)

    def set_events(self, events):
        rows=[]
        for i,event in enumerate(events):
            path=self.retr/f"{i}.json"
            dump(path,event)
            rows.append({"event":"reference_retrieval","seq":i,"path":f"/old/run/{i}.json","sha256":hashlib.sha256(path.read_bytes()).hexdigest()})
        (self.root/"execution/trace.jsonl").write_text("\n".join(map(json.dumps,rows)))

    def test_valid(self):
        r=audit_run(self.root)
        self.assertEqual((r["records"],r["successful_raw_lineage"],len(r["nonexact_queries"])),(1,1,0))

    def test_generated_library_gate_rejects_mismatched_metadata(self):
        self.assertTrue(validate_generated_library(self.lib)["metadata_identity_valid"])
        for old, new in (("Synthetic {A}", "Wrong {A}"), ("Ada Example", "Other Author"), ("2020", "2021")):
            with self.subTest(field=old):
                self.set_bib(self.bib.replace(old, new))
                self.assertTrue(validate_library(self.lib)["valid"])
                with self.assertRaisesRegex(BibliographyError, "Generated bibliography identity failed"):
                    validate_generated_library(self.lib)

    def test_title_mutation(self):
        self.set_bib(self.bib.replace("Synthetic {A}", "Wrong {A}"))
        with self.assertRaisesRegex(AuditError,"Metadata differs"):
            library(self.lib)

    def test_author_mutation(self):
        self.set_bib(self.bib.replace("Ada Example", "Other Author"))
        with self.assertRaisesRegex(AuditError,"/author"):
            library(self.lib)

    def test_year_mutation(self):
        self.set_bib(self.bib.replace("2020","2021"))
        with self.assertRaisesRegex(AuditError,"/year"):
            library(self.lib)

    def test_venue_mutation(self):
        self.set_bib(self.bib.replace("Fixture venue","Other venue"))
        with self.assertRaisesRegex(AuditError,"Venue/volume/pages mismatch"):
            audit_run(self.root)

    def test_duplicate_key(self):
        with self.assertRaisesRegex(AuditError,"Duplicate BibTeX key"):
            parse_bib(self.bib+"\n"+self.bib)

    def test_duplicate_field(self):
        with self.assertRaisesRegex(AuditError,"Duplicate field"):
            parse_bib(self.bib.replace("year={2020}","year={2020}, year={2020}"))

    def test_macro_not_silently_accepted(self):
        with self.assertRaisesRegex(AuditError,"Unsupported BibTeX syntax"):
            parse_bib(self.bib.replace("year={2020}","year=yearmacro"))

    def test_duplicate_json_key(self):
        (self.lib/"citation_map.json").write_text('{"k":1,"k":2}')
        with self.assertRaisesRegex(AuditError,"Duplicate JSON"):
            library(self.lib)

    def test_hash_mutation(self):
        with (self.retr/"1.json").open("a") as f: f.write(" ")
        with self.assertRaisesRegex(AuditError,"Receipt hash mismatch"):
            audit_run(self.root)

    def test_forged_record_even_with_recomputed_hash(self):
        selected={**self.selection,"record":{**self.record,"externalIds":{"DOI":"10.0000/wrong"}}}
        self.set_events([self.response,selected])
        with self.assertRaisesRegex(AuditError,"No preceding matching raw"):
            audit_run(self.root)

    def test_future_response(self):
        self.set_events([self.selection,self.response])
        with self.assertRaisesRegex(AuditError,"No preceding matching raw"):
            audit_run(self.root)

    def test_failed_response(self):
        self.set_events([{**self.response,"status":429},self.selection])
        with self.assertRaisesRegex(AuditError,"No preceding matching raw"):
            audit_run(self.root)

    def test_wrong_provider(self):
        self.set_events([self.response,{**self.selection,"provider":"openalex"}])
        with self.assertRaisesRegex(AuditError,"No preceding matching raw"):
            audit_run(self.root)

    def test_duplicate_prior_receipts_and_query_review(self):
        self.set_events([self.response,self.response,{**self.selection,"query":"Other title"},self.selection])
        r=audit_run(self.root)
        self.assertEqual(r["ambiguous_raw_lineage"],2)
        self.assertEqual(len(r["nonexact_queries"]),1)
        self.assertTrue(r["nonexact_queries"][0]["separate_exact_query"])

    def test_stale_pdf(self):
        (self.root/"final_paper.pdf").write_bytes(b"stale")
        with self.assertRaisesRegex(AuditError,"Final PDF handoff mismatch"):
            audit_run(self.root)

    def test_stale_candidate(self):
        (self.work/"formatted_candidate_v1.pdf").write_bytes(b"stale")
        with self.assertRaisesRegex(AuditError,"No retained byte-identical"):
            audit_run(self.root)

    def test_unknown_citation(self):
        (self.work/"formatted_candidate_v1.aux").write_text(r"\citation{Wrong}\bibcite{Wrong}{1}\bibdata{references}")
        with self.assertRaisesRegex(AuditError,"Unknown or unresolved"):
            audit_run(self.root)

    def test_copy_mismatch(self):
        (self.work/"references.bib").write_text("wrong")
        with self.assertRaisesRegex(AuditError,"Library handoff mismatch"):
            audit_run(self.root)

    def test_cli_review_status_and_exclusive_output(self):
        self.set_events([self.response,{**self.selection,"query":"Other title"}])
        script=ROOT / "paper-orchestra/scripts/audit_reference_identity.py"
        cmd=[sys.executable,str(script),"--run",str(self.root)]
        normal=subprocess.run(cmd,capture_output=True,text=True)
        self.assertEqual(normal.returncode,0)
        review=subprocess.run(cmd+["--strict-query"],capture_output=True,text=True)
        self.assertEqual(review.returncode,2)
        self.assertTrue(json.loads(review.stdout)["valid"])
        target=self.root/"output.json"
        subprocess.run(cmd+["--output",str(target)],check=True)
        previous=target.read_bytes()
        duplicate=subprocess.run(cmd+["--output",str(target)],capture_output=True)
        self.assertNotEqual(duplicate.returncode,0)
        self.assertEqual(target.read_bytes(),previous)

    def test_cli_invalid(self):
        self.set_bib(self.bib.replace("2020","2021"))
        p=subprocess.run([sys.executable,str(ROOT / "paper-orchestra/scripts/audit_reference_identity.py"),
                          "--library",str(self.lib)],capture_output=True,text=True)
        self.assertEqual(p.returncode,1)
        self.assertFalse(json.loads(p.stdout)["valid"])

    def test_bad_map_schema(self):
        self.mapping["Fixture"]["year"]=True
        dump(self.lib/"citation_map.json",self.mapping)
        with self.assertRaisesRegex(AuditError,"Incomplete or invalid"):
            library(self.lib)

    def test_path_escape(self):
        with tempfile.TemporaryDirectory() as external:
            path=Path(external)/"outside.json"
            path.write_bytes((self.retr/"1.json").read_bytes())
            (self.retr/"1.json").unlink()
            (self.retr/"1.json").symlink_to(path)
            with self.assertRaisesRegex(AuditError,"outside audit root"):
                audit_run(self.root)

    def test_library_directory_escape(self):
        with tempfile.TemporaryDirectory() as external:
            outside=Path(external)
            for p in self.lib.iterdir():
                p.rename(outside/p.name)
            self.lib.rmdir()
            self.lib.symlink_to(outside,target_is_directory=True)
            with self.assertRaisesRegex(AuditError,"Library directory outside"):
                audit_run(self.root)

    def test_nonmonotonic_trace(self):
        path=self.root/"execution/trace.jsonl"
        lines=path.read_text().splitlines()
        path.write_text("\n".join(reversed(lines)))
        with self.assertRaisesRegex(AuditError,"Nonmonotonic"):
            audit_run(self.root)

    def test_wildcard_does_not_hide_unapproved_key(self):
        (self.work/"formatted_candidate_v1.aux").write_text(r"\citation{*,Wrong}\bibcite{Fixture}{1}\bibdata{references}")
        with self.assertRaisesRegex(AuditError,"Unknown or unresolved"):
            audit_run(self.root)

    def test_crossref(self):
        r=crossref({"title":["A &amp; B"],"author":[{"given":"A","family":"B"}],"published":{"date-parts":[[2020,5]]},
            "abstract":"<jats:p>Words &amp; letters</jats:p>","container-title":["Journal"],"DOI":"10.0000/f",
            "type":"journal-article","volume":"1","page":"3-4"})
        self.assertEqual((r["title"],r["abstract"],r["publicationDate"],r["sourceDatePrecision"]),("A & B","Words & letters","2020-05","month"))
        self.assertEqual(r["journal"],{"name":"Journal","volume":"1","pages":"3-4"})

    def test_openalex(self):
        r=openalex({"title":"A","abstract_inverted_index":{"b":[1],"a":[0,2]},"primary_location":{"source":{"display_name":"J","type":"journal"}},
                   "biblio":{"first_page":"1","last_page":"3"}})
        self.assertEqual(r["abstract"],"a b a")
        self.assertEqual(r["journal"]["pages"],"1-3")


class ArchivedIdentityTests(unittest.TestCase):
    def test_retained_runs(self):
        for run, counts in {
            "reference-fix-e2e-complete": (45,45,525,18,1),
            "formatting-scope-e2e-final": (38,39,654,35,3),
            "revision-bibtex-e2e": (69,69,661,5,3),
        }.items():
            with self.subTest(run=run):
                root=ROOT/"validation"/run
                if not root.is_dir():
                    self.skipTest("Full archived runs are not installed")
                r=audit_run(root)
                self.assertEqual((r["records"],r["selected_receipts"],r["receipt_hashes"],
                                  len(r["final_cited_keys"]),len(r["nonexact_queries"])),counts)
                self.assertEqual(r["selected_receipts"],r["successful_raw_lineage"])
                self.assertTrue(validate_generated_library(root/"literature_agent_output")["metadata_identity_valid"])


@unittest.skipUnless(shutil.which("pdflatex") and shutil.which("bibtex"), "TeX unavailable")
class CompiledIdentityTests(unittest.TestCase):
    def test_compiled_false_acceptance_controls(self):
        from orchestra_bibliography import validate_manuscript
        from utils.pdf_utils import compile_latex
        mapping = {
            "ExampleA": {"citation_key":"ExampleA","title":"Synthetic Baseline Methods",
                         "authors":["Ada Example"],"venue":"Synthetic Journal","year":2020,"abstract":"Synthetic fixture A."},
            "ExampleB": {"citation_key":"ExampleB","title":"Synthetic Continuous Outcome",
                         "authors":["Ben Example"],"venue":"Synthetic Journal","year":2021,"abstract":"Synthetic fixture B."},
        }
        original = """@article{ExampleA,
  title={Synthetic Baseline Methods},
  author={Ada Example},
  journal={Synthetic Journal},
  year={2020}
}
@article{ExampleB,
  title={Synthetic Continuous Outcome},
  author={Ben Example},
  journal={Synthetic Journal},
  year={2021}
}
"""
        source = r"""\documentclass{article}
\begin{document}
Two invented reference records \cite{ExampleA,ExampleB}.
\bibliographystyle{plain}
\bibliography{references}
\end{document}
"""
        for name, bib, visible in [
            ("correct", original, ["ExampleA","ExampleB"]),
            ("wrong-title", original.replace("Synthetic Continuous Outcome","Synthetic Binary Outcome"), ["ExampleA"]),
            ("wrong-author-year", original.replace("Ben Example","Other Example").replace("2021","1999"), ["ExampleA","ExampleB"]),
        ]:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                path=Path(td)
                dump(path/"citation_map.json",mapping)
                (path/"references.bib").write_text(bib)
                (path/"paper.tex").write_text(source)
                compile_latex(str(path), str(path/"paper.pdf"), "paper")
                self.assertEqual(validate_manuscript(path,"paper",path/"citation_map.json")["visible_title_keys"],visible)
                if name=="correct":
                    self.assertTrue(validate_generated_library(path)["metadata_identity_valid"])
                else:
                    with self.assertRaises(BibliographyError):
                        validate_generated_library(path)


if __name__=="__main__":
    unittest.main()
