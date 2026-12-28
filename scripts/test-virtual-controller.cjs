const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm"), ts = require("typescript");
const code = ts.transpileModule(fs.readFileSync("src/index.tsx", "utf8"), {
  compilerOptions: {module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020}
}).outputText;
const ok = {installed:true, running:true, port:8787, agent_version:"2.9.146"};
function render(status=ok, busy=null, result={ok:true}) {
  const calls=[], toasts=[], states=[status, null, busy, null];
  const jsx=(type,props)=>({type,props}), m={exports:{}};
  const deps = {
    react:{useState:()=>[states.shift(),()=>{}],useEffect:()=>{}},
    "react/jsx-runtime":{jsx,jsxs:jsx,Fragment:"Fragment"},
    "@decky/ui":{PanelSection:"Section", PanelSectionRow:"Row",ButtonItem:"Button",Field:"Field",staticClasses:{}},
    "@decky/api":{definePlugin:fn=>fn, toaster:{toast:obj=>toasts.push(obj)},
      callable:key=>async (...args)=>{calls.push([key,...args]);return key==="status"?status:result}},
    "./SteamThemes":{installSteamThemes:()=>()=>{}}
  };
  vm.runInNewContext(code,{module:m,exports:m.exports,require:name=>deps[name]||{}});
  const tree=m.exports.default().content.type();
  const flat=n=>!n||typeof n!=="object"?[]:Array.isArray(n)?n.flatMap(flat):[n,...flat(n.props?.children)];
  const panel=flat(tree).find(n=>n.props.title==="Virtual Controller · Beta");
  const button=flat(panel).find(n=>n.type==="Button")?.props;
  return {calls,button,toasts};
}
(async()=>{
  assert.equal(render({...ok,installed:false}).button,undefined);
  for(const state of [render({...ok,running:false}),render({...ok,agent_version:"2.9.145"}),render(ok,"controller")]){
    assert(state.button.disabled);assert.deepEqual(state.calls,[]);
  }
  assert.equal(render({...ok,agent_version:"2.10.0"}).button.disabled,false);
  for(const result of [{ok:true},{ok:false,error:"Unsupported device"}]){
    const ui=render(ok,null,result);
    assert.deepEqual(ui.calls,[]);assert.equal(ui.button.disabled,false);
    await ui.button.onClick();
    assert.deepEqual(ui.calls[0],["open_virtual_controller"]);
    assert.equal(ui.calls.filter(x=>x[0]==="open_virtual_controller").length,1);
    assert.match(ui.toasts[0].body,result.ok?/Add to Steam/:/Unsupported device/);
  }
  console.log("PASS: Virtual Controller install opt-in, availability, bridge arguments and result feedback");
})().catch(error=>{console.error(error);process.exitCode=1});
