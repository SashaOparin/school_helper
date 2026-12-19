const path = require("node:path");

const common = {
  cwd: __dirname,
  interpreter: path.join(__dirname, "venv", "bin", "python"),
  exec_mode: "fork",
  instances: 1,
  kill_timeout: 10000,
};

module.exports = {
  apps: [
    { ...common, name: "school_tg", script: "main_tg.py" },
    { ...common, name: "school_max", script: "main_max.py" },
  ],
};
