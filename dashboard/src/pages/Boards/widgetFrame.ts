// No guest code, output or data is interpolated into srcdoc. The fixed frame
// constructs only the prevalidated HTML/SVG node tree returned by the worker.
export function frameDocument(): string {
  const nonce = Array.from(crypto.getRandomValues(new Uint8Array(18)), (n) =>
    n.toString(16).padStart(2, "0"),
  ).join("");
  return `<!doctype html><html><head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; object-src 'none'; connect-src 'none'">
<style>
*{box-sizing:border-box}html,body{margin:0;padding:0;overflow-wrap:anywhere}body{font:13px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--text)}body>main{display:flow-root;max-width:100%}button,select{font:inherit}svg{max-width:100%}[data-action],[data-row][data-col]{cursor:pointer} [tabindex]:focus-visible,button:focus-visible {outline:2px solid #507bea;outline-offset:-2px}
</style></head><body><main></main>
<script nonce="${nonce}">
window.addEventListener("message", function attach(e) {
  if(e.source!==parent||e.data!=="board:display"||!e.ports.length)return;
  window.removeEventListener("message",attach);
  const port=e.ports[0], root=document.querySelector("main");
  let revision,canPick,page,lastHeight,resizes;
  function send(kind,data={}){port.postMessage({...data,kind,revision})}
  function validPoint(el){
    return canPick && (!page || /^t[1-9]\\d*$/.test(el.dataset.table))
      && /^(0|[1-9]\\d*)$/.test(el.dataset.row) && /^(0|[1-9]\\d*)$/.test(el.dataset.col);
  }
  function create(node){
    if(typeof node==="string")return document.createTextNode(node);
    const el=node.svg?document.createElementNS("http://www.w3.org/2000/svg",node.tag):document.createElement(node.tag);
    for(const [name,value] of node.attrs)el.setAttribute(name,value);
    if(el.hasAttribute("data-action")||validPoint(el)){
      el.setAttribute("tabindex","0");
      if(!el.matches("button,select"))el.setAttribute("role","button");
    }
    for(const child of node.children)el.appendChild(create(child));
    return el;
  }
  // Viewport units and animated heights can otherwise feed back into the
  // parent indefinitely. Re-open measurement on the next redraw or gesture.
  function measure(){
    if(!revision || resizes>=8)return;
    const height=Math.ceil(Math.max(root.scrollHeight,root.getBoundingClientRect().height));
    if(height===lastHeight)return;
    lastHeight=height;resizes++;
    send("size",{height});
  }
  new ResizeObserver(measure).observe(root);
  port.onmessage=({data})=>{
    revision=data.revision;canPick=data.canPick;page=data.page;lastHeight=-1;resizes=0;
    try{
      document.documentElement.style.setProperty("--text",data.dark?"#e4e7ed":"#202838");
      document.documentElement.style.colorScheme=data.dark?"dark":"light";
      root.replaceChildren(...data.nodes.map(create));
      measure();send("painted");
    }catch{root.replaceChildren();send("error")}
  };
  function pick(e){
    if(!e.isTrusted)return;
    resizes=0;
    const el=e.target.closest("[data-action],[data-row][data-col]");
    if(!el||el.matches(":disabled"))return;
    if(e.type==="keydown"){
      if(!["Enter"," "].includes(e.key)||el.matches("button,select"))return;
      e.preventDefault();
    }
    if(el.matches("select")&&e.type!=="change")return;
    if(validPoint(el))
      send("point",{table:el.dataset.table,row:Number(el.dataset.row),col:Number(el.dataset.col)});
    if(el.hasAttribute("data-action"))send("action",{action:el.dataset.action,value:el.dataset.value??el.value??""});
  }
  for(const event of ["click","change","keydown"])root.addEventListener(event,pick);
});
</script></body></html>`;
}
