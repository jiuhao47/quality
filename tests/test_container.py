"""Opt-in real toolchain tests using a disposable project, without network."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ENTRY = Path(__file__).parents[1] / "quality"


@unittest.skipUnless(os.environ.get("QUALITY_DOCKER_TESTS") == "1", "set QUALITY_DOCKER_TESTS=1")
class ContainerTests(unittest.TestCase):
    def invoke(self, root, command, *paths):
        return subprocess.run(
            [str(ENTRY), "--project", str(root), command, *paths],
            capture_output=True,
            text=True,
            # A full lint pass can start a dozen separate image workers.
            timeout=360 if command == "lint-all" else 120,
        )

    def test_multilanguage_format_and_static_checks_on_unrelated_project(self):
        with tempfile.TemporaryDirectory(prefix="quality project ") as directory:
            root = Path(directory)
            files = {
                "main.py": "value:int=1\n",
                "main.cpp": "int main(){return 0;}\n",
                "Main.java": "class Main{public static void main(String[] args){}}\n",
                "hello.sh": "#!/bin/sh\nprintf '%s\\n' ok\n",
                "data.json": '{"hello":1}\n',
                "config.yaml": "hello: world\n",
                "README.md": "# Example\n\nA standalone project.\n",
                "main.ts": "const value:number=1;\nconsole.log(value);\n",
                "Dockerfile": "FROM scratch\nCOPY README.md /README.md\n",
                "go/go.mod": "module example.local/quality\n\ngo 1.26.0\n",
                "go/main.go": "package main\nfunc main(){println(1)}\n",
                "rust/Cargo.toml": '[package]\nname = "quality-test"\nversion = "0.1.0"\nedition = "2024"\n',
                "rust/Cargo.lock": 'version = 4\n\n[[package]]\nname = "quality-test"\nversion = "0.1.0"\n',
                "rust/src/main.rs": 'fn main(){println!("ok");}\n',
            }
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            result = self.invoke(root, "format")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            for command in ["format-check", "lint-all"]:
                result = self.invoke(root, command)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            after = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            self.assertEqual(after, before)

    def test_unformatted_go_fails_without_rewriting_and_run_propagates_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "bad.go"
            original = b"package main\nfunc main(){println(1)}\n"
            source.write_bytes(original)
            result = self.invoke(root, "format-check", "bad.go")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("need formatting", result.stdout)
            self.assertEqual(source.read_bytes(), original)
            result = self.invoke(root, "run", "sh", "-c", "exit 7")
            self.assertEqual(result.returncode, 7)

    def test_format_check_preserves_format_only_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.py").write_text("import os\n")
            (root / "ignored.md").write_text("#  Ignored\n")
            (root / ".prettierignore").write_text("ignored.md\n")
            result = self.invoke(root, "format-check", "a.py", "ignored.md")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_explicit_workflow_and_cpp_checks_use_their_components(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "main.cpp").write_text("int main() { return 0; }\n")
            workflows = root / ".github/workflows"
            workflows.mkdir(parents=True)
            (workflows / "simple.yml").write_text(
                "name: CI\n'on': push\npermissions: {}\njobs:\n"
                "  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
            )
            result = self.invoke(
                root,
                "check",
                "--capability",
                "github-actions:lint",
                "--capability",
                "cpp:analysis",
                "--",
                "main.cpp",
                ".github/workflows/simple.yml",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_eslint_uses_project_configuration_for_module_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "package with spaces"
            project.mkdir()
            source = project / "app.mjs"
            source.write_text("const unused = 1;\n")
            config = project / "eslint.config.mjs"
            args = ("check", "--capability", "javascript:lint", "--", str(source.relative_to(root)))
            result = self.invoke(root, *args)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("No ESLint configuration found", result.stdout)
            config.write_text("export default [{rules: {'no-unused-vars': 'error'}}];\n")
            result = self.invoke(root, *args)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("no-unused-vars", result.stdout)
            config.unlink()
            (project / ".eslintrc.json").write_text(
                '{"parserOptions":{"ecmaVersion":2022,"sourceType":"module"},'
                '"rules":{"no-unused-vars":"error"}}\n'
            )
            result = self.invoke(root, "lint-all", "--", str(source.relative_to(root)))
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("no-unused-vars", result.stdout)
            source.write_text("console.log('done');\n")
            result = self.invoke(root, *args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_typescript_checks_references_without_writing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configs = {
                "tsconfig.json": {"files": [], "references": [{"path": "./app"}]},
                "lib/tsconfig.json": {
                    "compilerOptions": {"composite": True, "outDir": "out", "strict": True},
                    "files": ["index.ts"],
                },
                "app/tsconfig.json": {
                    "compilerOptions": {"composite": True, "outDir": "out", "strict": True},
                    "files": ["index.ts"],
                    "references": [{"path": "../lib"}],
                },
            }
            for name, config in configs.items():
                path = root / name
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps(config) + "\n")
            (root / "lib/index.ts").write_text("export const count = 1;\n")
            app = root / "app/index.ts"
            imports = 'import { count } from "../lib/out/index.js";\n'
            app.write_text(imports + "export const result: string = count;\n")
            args = ("check", "--capability", "typescript:types", "--")
            result = self.invoke(root, *args, "tsconfig.json")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("TS2322", result.stdout)
            app.write_text(imports + "export const result: number = count;\n")
            before = {path.relative_to(root) for path in root.rglob("*")}
            result = self.invoke(root, *args, "app/index.ts")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual({path.relative_to(root) for path in root.rglob("*")}, before)
            (root / "app/outside.ts").write_text("export const unused = 1;\n")
            result = self.invoke(root, *args, "app/outside.ts")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("outside the TypeScript project", result.stdout)

    def test_local_schema_binding_includes_only_selected_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "quality.toml").write_text('[quality.schemas]\n"*.yaml" = "schema.json"\n')
            (root / "schema.json").write_text(
                '{"type":"object","properties":{"port":{"type":"integer"}}}\n'
            )
            (root / "invalid.yaml").write_text('port: "abc"\n')
            (root / "valid.yaml").write_text("port: 123\n")
            args = ("check", "--capability", "schema:check", "--")
            result = self.invoke(root, *args, "valid.yaml")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            result = self.invoke(root, *args, "invalid.yaml")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("is not of type 'integer'", result.stdout)
            self.assertEqual((root / "invalid.yaml").read_text(), 'port: "abc"\n')


if __name__ == "__main__":
    unittest.main()
