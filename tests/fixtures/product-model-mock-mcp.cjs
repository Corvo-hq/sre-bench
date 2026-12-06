const readline = require("node:readline");
readline.createInterface({input: process.stdin}).on("line", line => {
  const {id, method, params} = JSON.parse(line);
  if (id === undefined) return;
  const result = method === "initialize"
    ? {protocolVersion: params.protocolVersion, capabilities:{tools:{}}, serverInfo:{name:"probe",version:"1"}}
    : {tools:[{name:process.argv[2] ?? "signoz_query_metrics",description:"Query synthetic metrics",inputSchema:{type:"object",properties:{query:{type:"string"}}}}]};
  console.log(JSON.stringify({jsonrpc:"2.0",id,result}));
});
