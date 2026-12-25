const assert = require('node:assert/strict')
const workflow = require('../n8n_workflow_template.json')
const vector = require('../../contracts/fixtures/signing.json')
const req = JSON.parse(vector.raw_body)
const env = { AG_SECRET:vector.test_secret,AG_TARGET:req.target_url, AG_REQUEST_KEY:req.idempotency_key }
function run(name,json){
  const node=workflow.nodes.find(n=>n.name===name)
  const fn=new Function('require','$env','$input','Date', node.parameters.jsCode)
  return fn(require,env,{first:()=>({json})},{now:()=>1000*Number(vector.timestamp)})[0].json
}
const a=run('Sign request',{amount:150})
assert.equal(a.raw,vector.raw_body)
assert.equal(a.sig,vector.execute_signature)
const b=run('Sign status',{action_id:vector.get_path.split('/').pop()})
assert.equal(b.sig,vector.get_signature)
for(const {main} of Object.values(workflow.connections))
  for(const {node} of main.flat())assert(workflow.nodes.some(n=>n.name===node))
console.log("n8n: both signing vectors and workflow references OK")
const condition=workflow.nodes.find(n=>n.name==='Check again').parameters.conditions.conditions[0]
const follow = new Function('$json','$runIndex','return ('+condition.leftValue.slice(3,-2)+')')
const action_id=vector.get_path.split('/').pop()
assert(follow({action_id,status:'awaiting_approval'},0))
assert(follow({action_id,code:'in_flight'},0))
assert(!follow({action_id,status:'executing'},5))
assert(!follow({action_id,status:'succeeded'},1))
assert(!follow({action_id,code:'outcome_unknown'},1))
assert(!follow({action_id,code:'payload_mismatch'},1))
