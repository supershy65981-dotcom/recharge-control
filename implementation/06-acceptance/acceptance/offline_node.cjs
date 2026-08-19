"use strict";

function blocked(name) {
  return function () {
    throw new Error(`offline acceptance blocked operation: ${name}`);
  };
}

const net = require("node:net");
const http = require("node:http");
const https = require("node:https");
const dns = require("node:dns");
const childProcess = require("node:child_process");

net.connect = blocked("net.connect");
net.createConnection = blocked("net.createConnection");
http.request = blocked("http.request");
http.get = blocked("http.get");
https.request = blocked("https.request");
https.get = blocked("https.get");
dns.lookup = blocked("dns.lookup");
dns.resolve = blocked("dns.resolve");
childProcess.exec = blocked("child_process.exec");
childProcess.execFile = blocked("child_process.execFile");
childProcess.spawn = blocked("child_process.spawn");
childProcess.fork = blocked("child_process.fork");
