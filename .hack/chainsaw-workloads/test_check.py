"""Offline tests for check.py."""

import pathlib
import tempfile
import textwrap
import unittest

import check

DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: app
spec:
  replicas: 2
  template:
    spec:
      containers:
      - name: app
        image: busybox
"""

CRONJOB = """\
apiVersion: batch/v1
kind: CronJob
metadata:
  name: job
spec:
  schedule: "*/1 * * * *"
  jobTemplate:
    spec:
      template:
        spec:
          containers:
          - name: job
            image: busybox
"""

TEST = """\
apiVersion: chainsaw.kyverno.io/v1alpha1
kind: Test
metadata:
  name: test
spec:
  steps:
  - try:
    - apply:
        file: resources.yaml
    - assert:
        file: resources-assert.yaml
"""


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.policy = self.root / "policy"
        self.tests = self.policy / ".chainsaw-test"
        self.tests.mkdir(parents=True)
        (self.policy / "policy.yaml").write_text("kind: ValidatingPolicy\n")
        (self.tests / "chainsaw-test.yaml").write_text(TEST)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        path = self.tests / name
        path.write_text(text)
        return path

    def test_reports_running_workloads(self):
        self.write("resources.yaml", DEPLOYMENT + "---\n" + CRONJOB)
        problems = check.process(self.root, fix=False)
        self.assertEqual(len(problems), 2)
        self.assertIn("Deployment sets spec.replicas: 2", problems[0])
        self.assertIn("CronJob doesn't set spec.suspend", problems[1])

    def test_fix_makes_workloads_inert_and_keeps_the_rest(self):
        path = self.write("resources.yaml", DEPLOYMENT + "---\n" + CRONJOB)
        check.process(self.root, fix=True)
        text = path.read_text()
        self.assertIn("spec:\n  replicas: 0\n  template:", text)
        self.assertIn("spec:\n  suspend: true\n  schedule:", text)
        self.assertIn("      - name: app\n        image: busybox\n", text)
        self.assertEqual(check.process(self.root, fix=False), [])

    def test_assert_files_are_updated_but_not_extended(self):
        self.write("resources.yaml", DEPLOYMENT)
        assert_path = self.write("resources-assert.yaml", DEPLOYMENT + "---\n" + CRONJOB)
        check.process(self.root, fix=True)
        text = assert_path.read_text()
        self.assertIn("  replicas: 0\n", text)
        self.assertNotIn("suspend", text)

    def test_policy_that_reads_the_field_exempts_the_directory(self):
        (self.policy / "policy.yaml").write_text("expression: object.spec.replicas >= 2\n")
        self.write("resources.yaml", DEPLOYMENT + "---\n" + CRONJOB)
        problems = check.process(self.root, fix=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("CronJob", problems[0])

    def test_allow_marker_exempts_a_document(self):
        self.write("resources.yaml", "# chainsaw-workloads: allow\n" + DEPLOYMENT + "---\n" + CRONJOB)
        problems = check.process(self.root, fix=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("CronJob", problems[0])

    def test_replication_controller_is_checked(self):
        self.write("resources.yaml", DEPLOYMENT.replace("apps/v1", "v1").replace("kind: Deployment", "kind: ReplicationController"))
        problems = check.process(self.root, fix=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("ReplicationController sets spec.replicas: 2", problems[0])

    def test_prose_about_the_field_doesnt_exempt_the_directory(self):
        (self.policy / "policy.yaml").write_text("description: Spreads replicas of a Deployment across zones.\n")
        self.write("resources.yaml", DEPLOYMENT)
        self.assertEqual(len(check.process(self.root, fix=False)), 1)

    def test_patch_path_exempts_the_directory(self):
        (self.policy / "policy.yaml").write_text("path: /spec/replicas\n")
        self.write("resources.yaml", DEPLOYMENT)
        self.assertEqual(check.process(self.root, fix=False), [])

    def test_workload_used_by_a_script_is_exempt(self):
        (self.tests / "chainsaw-test.yaml").write_text(TEST + """\
    - script:
        content: kubectl rollout status deployment/app -n test
""")
        self.write("resources.yaml", DEPLOYMENT + "---\n" + CRONJOB)
        problems = check.process(self.root, fix=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("CronJob", problems[0])

    def test_cli_patched_resources_get_the_field_added(self):
        self.write("resources.yaml", CRONJOB)
        assert_path = self.write("resources-assert.yaml", CRONJOB)
        cli = self.policy / ".kyverno-test"
        cli.mkdir()
        (cli / "kyverno-test.yaml").write_text("results:\n- patchedResources: ../.chainsaw-test/resources-assert.yaml\n")
        check.process(self.root, fix=True)
        self.assertIn("  suspend: true\n", assert_path.read_text())

    def test_job_is_suspended(self):
        job = CRONJOB.replace("kind: CronJob", "kind: Job").replace('  schedule: "*/1 * * * *"\n', "")
        path = self.write("resources.yaml", job)
        check.process(self.root, fix=True)
        self.assertIn("spec:\n  suspend: true\n  jobTemplate:", path.read_text())

    def test_daemonset_is_ignored(self):
        self.write("resources.yaml", DEPLOYMENT.replace("kind: Deployment", "kind: DaemonSet").replace("  replicas: 2\n", ""))
        self.assertEqual(check.process(self.root, fix=False), [])

    def test_test_file_is_found_by_kind_not_name(self):
        (self.tests / "chainsaw-test.yaml").unlink()
        sub = self.tests / "resources"
        sub.mkdir()
        (sub / "test.yaml").write_text(TEST.replace("file: resources-assert.yaml", "file: ../resources-assert.yaml")
                                       .replace("file: resources.yaml", "file: ../resources.yaml"))
        self.write("resources.yaml", DEPLOYMENT)
        assert_path = self.write("resources-assert.yaml", CRONJOB)
        check.process(self.root, fix=True)
        self.assertNotIn("suspend", assert_path.read_text())

    def test_inline_resources_are_checked(self):
        inline = """\
apiVersion: chainsaw.kyverno.io/v1alpha1
kind: Test
metadata:
  name: test
spec:
  steps:
  - try:
    - apply:
        resource:
          apiVersion: apps/v1
          kind: Deployment
          metadata:
            name: app
          spec:
            template:
              spec:
                containers: [{name: app, image: busybox}]
    - assert:
        resource:
          apiVersion: apps/v1
          kind: Deployment
          metadata:
            name: app
          spec:
            template: {}
"""
        test_path = self.write("chainsaw-test.yaml", inline)
        self.assertEqual(len(check.process(self.root, fix=False)), 1)
        check.process(self.root, fix=True)
        text = test_path.read_text()
        self.assertEqual(text.count("            replicas: 0\n"), 1)
        self.assertIn("    - apply:\n        resource:\n          apiVersion: apps/v1\n", text)
        self.assertEqual(check.process(self.root, fix=False), [])

    def test_names_outside_scripts_dont_exempt(self):
        (self.tests / "chainsaw-test.yaml").write_text(TEST + """\
    - apply:
        resource:
          kind: PolicyException
          spec:
            matchConditions:
            - expression: object.metadata.name == 'app'
""")
        self.write("resources.yaml", DEPLOYMENT)
        self.assertEqual(len(check.process(self.root, fix=False)), 1)

    def test_other_kinds_are_ignored(self):
        self.write("resources.yaml", textwrap.dedent("""\
            apiVersion: v1
            kind: Pod
            metadata:
              name: pod
            spec:
              containers:
              - name: app
                image: busybox
            """))
        self.assertEqual(check.process(self.root, fix=False), [])


if __name__ == "__main__":
    unittest.main()
