// Check a TypeScript config and its references without writing project output.
"use strict";

const path = require("node:path");

const [, , config, ...requested] = process.argv;
const cwd = path.dirname(config);
let typescriptPath;
try {
  typescriptPath = require.resolve("typescript", { paths: [cwd] });
} catch (error) {
  if (error.code !== "MODULE_NOT_FOUND") throw error;
  typescriptPath = "/usr/local/lib/node_modules/typescript";
}
const ts = require(typescriptPath);
const written = new Map();
const directories = new Set();
const checked = new Set();
const formatHost = {
  getCanonicalFileName: (file) => file,
  getCurrentDirectory: ts.sys.getCurrentDirectory,
  getNewLine: () => ts.sys.newLine,
};
const diagnostics = [];
const key = (file) => path.resolve(file);

const system = {
  ...ts.sys,
  readFile(file) {
    return written.get(key(file)) ?? ts.sys.readFile(file);
  },
  fileExists(file) {
    return written.has(key(file)) || ts.sys.fileExists(file);
  },
  directoryExists(dir) {
    return directories.has(key(dir)) || ts.sys.directoryExists(dir);
  },
  getModifiedTime(file) {
    return written.has(key(file)) ? new Date() : ts.sys.getModifiedTime(file);
  },
  writeFile(file, data) {
    written.set(key(file), data);
    system.createDirectory(path.dirname(file));
  },
  createDirectory(dir) {
    for (
      let entry = key(dir);
      !directories.has(entry);
      entry = path.dirname(entry)
    ) {
      directories.add(entry);
    }
  },
  setModifiedTime() {},
  deleteFile(file) {
    written.delete(key(file));
  },
  // The builder uses its host for status output as well as generated files.
  write() {},
};

const host = ts.createSolutionBuilderHost(system, undefined, (diagnostic) => {
  diagnostics.push(ts.formatDiagnostic(diagnostic, formatHost).trimEnd());
});
host.afterProgramEmitAndDiagnostics = (builderProgram) => {
  for (const file of builderProgram.getProgram().getSourceFiles()) {
    checked.add(key(file.fileName));
  }
};
const builder = ts.createSolutionBuilder(host, [config], {
  force: true,
  noCheck: false,
});
const status = builder.build();
process.stdout.write(
  JSON.stringify({
    status,
    diagnostics,
    unchecked: requested.filter((file) => !checked.has(key(file))),
  }),
);
