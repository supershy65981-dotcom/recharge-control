"use strict";

const net = require("node:net");
const childProcess = require("node:child_process");

function expectBlocked(operation) {
  try {
    operation();
  } catch (error) {
    if (String(error.message).includes("offline acceptance blocked operation")) {
      return;
    }
    throw error;
  }
  throw new Error("offline guard did not block the synthetic probe");
}

expectBlocked(() => net.connect({ host: "192.0.2.1", port: 9 }));
expectBlocked(() => childProcess.spawn("SYNTHETIC-NOT-A-COMMAND", []));
