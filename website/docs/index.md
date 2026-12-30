---
# The home page is hand-written HTML in the datasheet layout; base.html
# supplies the header and footer. Section ids are linked from README.md.
document: Booley product datasheet
---

<!-- Masthead: the part number is the one loud element on the page -->
  <section class="mast" aria-labelledby="part">
    <h1 class="mast__part" id="part">BOOLEY</h1>
    <p class="mast__title">Open-source Agentic Development Environment (ADE) for RTL design and verification</p>
  </section>

  <div class="front">
    <section aria-labelledby="description" class="desc">
      <h2 class="sec" id="description"><span class="n">1</span>Description</h2>
      <p>Booley combines the speed of agentic workflows with strict,
      deterministic EDA checks and thorough reviews by engineers and LLMs.
      Agents get every tool hardware design needs, safely sandboxed. You get a
      control panel to orchestrate them and design metrics taken from the EDA
      tools’ reports, not from an agent’s summary.</p>
    </section>

    <div class="order" aria-labelledby="order-h">
      <div class="order__h" id="order-h">Quick start</div>
<pre><code style="all:unset"><span class="p">$ </span>pipx install booley-rtl
<span class="p">$ </span>booley bootstrap
<span class="p">$ </span>cd your-rtl-project
<span class="p">$ </span>booley init</code></pre>
      <div class="order__f">Then follow the
      <a href="docs/setup/">setup guide</a>. Or
      <a href="demo/">try the demo in your browser</a>, with nothing to
      install.</div>
    </div>
  </div>

  <!-- Word for word the README's "What it does" list, same order. Each
       row: the feature's name, then what it does and why it matters. -->
  <section aria-labelledby="features">
    <h2 class="sec" id="features"><span class="n">2</span>Features</h2>
    <dl class="feat">
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <rect class="fi-dash" x="3" y="7.5" width="22" height="17.5" rx="2"/>
          <path class="fi-acc"
            d="M14 7.5V2.3M11.6 4.5L14 2.1L16.4 4.5"/>
          <path class="fi-ink"
            d="M11.4 15V13a2.6 2.6 0 0 1 5.2 0v2"/>
          <rect class="fi-ok" x="9.2" y="15" width="9.6" height="6.8" rx="1.2"/>
          <circle class="fi-dot" cx="14" cy="18.4" r="1.15"/>
        </svg>Sandboxed agents</dt>
        <dd>Agents run in the Booley Sandbox, a container that sees only your
        project, with internet access limited to the LLM provider. You can leave
        one running unattended on a long task; it can’t touch the rest of your
        machine.</dd>
      </div>
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <rect class="fi-fill" x="2.5" y="5" width="23" height="17" rx="2.5"/>
          <path class="fi-acc-bold" d="M4.5 22H23.5"/>
          <path class="fi-acc" d="M8 10.5L11.8 13.5L8 16.5"/>
          <path class="fi-ink" d="M14.2 16.5H20"/>
        </svg>One command per job</dt>
        <dd>Simulate, synthesize, lint, build for FPGA: one short command each,
        for agents and humans, the same whichever EDA tool runs underneath
        (built on open-source <a
        href="https://github.com/olofk/fusesoc">FuseSoC</a>). Booley reads the
        numbers out of the tool’s reports, so no agent spends tokens on ad-hoc
        scripts or misreads a log.</dd>
      </div>
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <path class="fi-ink" d="M7 14C11.5 14 11 6.5 16 6.5H20"/>
          <path class="fi-ink" d="M7 14H20"/>
          <path class="fi-ink" d="M7 14C11.5 14 11 21.5 16 21.5H20"/>
          <circle class="fi-ink-fill" cx="5" cy="14" r="2.2"/>
          <circle class="fi-acc-fill" cx="22.5" cy="6.5" r="2.3"/>
          <circle class="fi-acc-fill" cx="22.5" cy="14" r="2.3"/>
          <circle class="fi-acc-fill" cx="22.5" cy="21.5" r="2.3"/>
        </svg>Many agents at once</dt>
        <dd>Run several Claude Code and Codex agents side by side in Booley UI,
        a web interface in your browser built on open-source <a
        href="https://github.com/pingdotgg/t3code">T3 Code</a>. Each agent works
        in its own git worktree and branch, so they never overwrite each
        other.</dd>
      </div>
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <path class="fi-fill"
            d="M2.5 6.5H25.5V18.5H16.5V17A1.2 1.2 0 0 0 14.1 17V18.5H2.5Z"/>
          <rect class="fi-ok" x="5" y="9" width="5" height="6.2" rx="0.8"/>
          <rect class="fi-ok" x="11.5" y="9" width="5" height="6.2" rx="0.8"/>
          <rect class="fi-dash" x="18" y="9" width="5" height="6.2" rx="0.8"/>
          <path class="fi-ink"
            d="M5.5 18.5V22M8.5 18.5V22M11.5 18.5V22M19 18.5V22M22 18.5V22"/>
        </svg>Memory-aware scheduling</dt>
        <dd>A built-in scheduler learns how much memory each simulation or
        synthesis run needs and starts as many together as your machine can
        hold. Several agents can launch EDA tools at once without running the
        machine out of memory.</dd>
      </div>
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <path class="fi-ink" d="M3.5 23.5H24.5"/>
          <path class="fi-acc-dash" d="M3.5 7.5H24.5"/>
          <path class="fi-acc" d="M3.5 5.5V9.5M24.5 5.5V9.5"/>
          <rect class="fi-fill" x="5.5" y="13.5" width="4.4" height="10"
            rx="0.7"/>
          <rect class="fi-ok" x="11.8" y="9.5" width="4.4" height="14"
            rx="0.7"/>
          <rect class="fi-fill" x="18.1" y="15.5" width="4.4" height="8"
            rx="0.7"/>
        </svg>Design metrics with limits</dt>
        <dd>Set limits on area, timing, coverage, lint findings, cycle counts or
        mutation score. One command measures a commit against all of them and
        writes a report, so a change that cuts area but halves Fmax fails
        instead of slipping through.</dd>
      </div>
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <path class="fi-ink"
            d="M2.5 11.5H6V6.5H12.5V11.5H18.5V6.5H25.5"/>
          <path class="fi-ok"
            d="M9.5 16H19.5L21.8 19.2L19.5 22.4H9.5L7.2 19.2Z"/>
          <path class="fi-ink" d="M2.5 16H5L7.2 19.2L5 22.4H2.5"/>
          <path class="fi-ink" d="M25.5 16H24L21.8 19.2L24 22.4H25.5"/>
          <path class="fi-acc" d="M14.5 4.2V25.5"/>
          <path class="fi-acc-fill" d="M12.2 2.8H16.8L14.5 5.6Z"/>
        </svg>Waveform queries</dt>
        <dd>The agent asks questions of real simulation traces (“when did
        <code>data_o</code> equal <code>0xDEADBEEF</code>?”) and can open a
        scoped waveform view for you in Booley UI. Without these queries, an
        agent can’t read a waveform file and has to reason about a complex bug
        from the code alone, which is error-prone.</dd>
      </div>
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <path class="fi-ink" d="M2 5.2H5.5M2 9.2H5.5M14.5 7.2H18"/>
          <path class="fi-fill"
            d="M5.5 3.2H10.5A4 4 0 0 1 10.5 11.2H5.5Z"/>
          <path class="fi-acc"
            d="M21 7.2C24.8 7.5 25.2 15.5 22.4 18.2"/>
          <path class="fi-acc" d="M21.8 15.8L22 18.5L24.7 18.1"/>
          <path class="fi-ink"
            d="M2 18.8H5.5M2 22.8H5.5M18.7 20.8H21.5"/>
          <path class="fi-fill"
            d="M5.5 16.8H10.5A4 4 0 0 1 10.5 24.8H5.5Z"/>
          <circle class="fi-ok" cx="16.6" cy="20.8" r="2.1"/>
        </svg>Mutation testing</dt>
        <dd>Booley plants small bugs in the RTL and counts how many the
        testbench catches. The resulting mutation score gives the agent a number
        to improve its testbench against.</dd>
      </div>
      <div>
        <dt><svg class="feat__ic" viewBox="0 0 28 28" aria-hidden="true"
            focusable="false">
          <rect class="fi-fill" x="3.5" y="3.5" width="21" height="21" rx="2"/>
          <path class="fi-ink" d="M7 9.2H14.5M7 14H13.5M7 18.8H14.5"/>
          <path class="fi-acc" d="M17.2 9.2L18.6 10.6L21.2 7.8"/>
          <path class="fi-acc" d="M17.2 14L18.6 15.4L21.2 12.6"/>
          <path class="fi-acc" d="M17.2 18.8L18.6 20.2L21.2 17.4"/>
        </svg>Independent reviewers</dt>
        <dd>AI reviewers that didn’t write the code follow guides written by
        hardware engineers, covering common RTL bugs, style rules and typical
        optimization opportunities. They catch bugs and rule violations that
        deterministic EDA tools can’t.</dd>
      </div>
    </dl>
  </section>

  <!-- Figure 1: where Booley runs. The switch flips Local / Server; your PC
       keeps its place while the Sandbox moves to the server (the script
       below). Desktop animates one drawing; phones show one stacked drawing
       per setup. -->
  <figure class="dep" id="fig2" data-mode="local" aria-labelledby="fig2cap">
    <div class="dep__switch" role="group"
      aria-label="Setup shown in Figure 1" hidden>
      <span class="dep__thumb" aria-hidden="true"></span>
      <button type="button" data-mode="local" aria-pressed="true">Local setup</button>
      <button type="button" data-mode="server" aria-pressed="false">Server setup<small>in progress</small></button>
    </div>
    <div class="fig__frame">
      <svg class="dep-wide" viewBox="0 0 890 460" role="img"
        aria-label="Local setup: a browser, the Booley Sandbox, the egress
        proxy, and licensed EDA tools all run on your PC.">
        <defs>
          <marker id="f2a" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path class="ah" d="M0 1.5 L10 5 L0 8.5 z"/></marker>
        </defs>


        <!-- the server: shown in server mode only -->
        <g class="only-server">
          <rect class="mach" x="470" y="64" width="410" height="384"/>
          <text class="m" x="486" y="90">Server</text>
          <rect class="wipbox" x="548" y="79" width="7" height="7"/>
          <text class="wip" x="561" y="88">In progress</text>
        </g>

        <!-- your PC: the same box in both setups; only its contents change -->
        <g class="pc">
          <rect class="mach" x="10" y="64" width="410" height="384"/>
          <text class="m" x="26" y="90">Your PC</text>
          <rect class="bx" x="36" y="114" width="124" height="46"/>
          <text class="t" x="98" y="134" text-anchor="middle">Browser</text>
          <text class="s2" x="98" y="151" text-anchor="middle">Booley UI</text>
          <g class="only-local">
            <path class="ln" d="M98 160 V245 H190" marker-end="url(#f2a)"/>
            <text class="e" x="106" y="207">web UI</text>
          </g>
          <text class="note only-server" x="215" y="300"
            text-anchor="middle">Only the browser runs here.</text>
        </g>

        <!-- server mode: the browser reaches its Sandbox over the network
             (drawn above the PC box) -->
        <g class="only-server">
          <path class="ln" d="M160 137 H560 V245 H650" marker-end="url(#f2a)"/>
          <text class="e" x="310" y="129" text-anchor="middle">SSH / tunnel</text>
        </g>

        <!-- everything that moves to the server: Sandbox, egress proxy, licensed tools -->
        <g class="mv">
          <rect class="bx" x="296" y="8" width="120" height="40"/>
          <text class="t" x="356" y="33" text-anchor="middle">The Internet</text>
          <path class="ln" d="M356 48 V104" marker-start="url(#f2a)" marker-end="url(#f2a)"/>
          <text class="e" x="348" y="84" text-anchor="end">LLM provider only</text>
          <rect class="bx" x="296" y="104" width="120" height="46"/>
          <text class="t" x="356" y="132" text-anchor="middle">Egress proxy</text>
          <path class="ln" d="M356 150 V176"/>

          <g class="only-server">
            <path class="chip ghost" d="M218 188 H305 A8 8 0 0 0 321 188 H408 V414 H218 Z"/>
            <path class="chip ghost" d="M212 182 H299 A8 8 0 0 0 315 182 H402 V408 H212 Z"/>
          </g>
          <path class="chip" d="M206 176 H293 A8 8 0 0 0 309 176 H396 V402 H206 Z"/>
          <text class="e only-server" x="206" y="170">One Sandbox per user</text>
          <text class="mark" x="301" y="199" text-anchor="middle">BOOLEY SANDBOX</text>
          <text class="s2" x="301" y="214" text-anchor="middle">Docker container</text>
          <rect class="blk" x="222" y="224" width="158" height="42"/>
          <text class="t2" x="301" y="242" text-anchor="middle">Developer Agent</text>
          <text class="s2" x="301" y="258" text-anchor="middle">Claude Code or Codex</text>
          <rect class="blk" x="222" y="274" width="158" height="42"/>
          <text class="t2" x="301" y="292" text-anchor="middle">Project</text>
          <text class="s2" x="301" y="308" text-anchor="middle">RTL, testbenches</text>
          <rect class="blk" x="222" y="324" width="158" height="52"/>
          <text class="t2" x="301" y="345" text-anchor="middle">EDA tools</text>
          <text class="s2" x="301" y="363" text-anchor="middle">Verilator, Icarus, Yosys</text>
          <path class="ln" d="M190 245 H206 M190 350 H206"/>

          <rect class="bx" x="36" y="384" width="160" height="50"/>
          <text class="t2" x="116" y="404" text-anchor="middle">Licensed EDA tools</text>
          <text class="s2" x="116" y="422" text-anchor="middle">installed outside the container</text>
          <path class="ln" d="M100 384 V350 H190" marker-end="url(#f2a)"/>
          <text class="e" x="108" y="372">read-only</text>
        </g>
      </svg>

      <svg class="dep-tall dep-tall--local" viewBox="0 0 390 516" role="img"
        aria-label="Local setup: a browser, the Booley Sandbox, the egress
        proxy, and licensed EDA tools all run on your PC.">
        <defs>
          <marker id="f2l" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="10" markerHeight="10" markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path class="ah" d="M0 1.5 L10 5 L0 8.5 z"/></marker>
        </defs>
        <rect class="bx" x="236" y="8" width="130" height="40"/>
        <text class="t" x="301" y="33" text-anchor="middle">The Internet</text>

        <rect class="mach" x="4" y="64" width="382" height="446"/>
        <text class="m" x="20" y="88">Your PC</text>
        <path class="ln" d="M301 48 V108" marker-start="url(#f2l)" marker-end="url(#f2l)"/>
        <text class="e" x="293" y="84" text-anchor="end">LLM provider only</text>
        <rect class="bx" x="24" y="108" width="140" height="46"/>
        <text class="t" x="94" y="128" text-anchor="middle">Browser</text>
        <text class="s2" x="94" y="145" text-anchor="middle">Booley UI</text>
        <rect class="bx" x="236" y="108" width="130" height="46"/>
        <text class="t" x="301" y="136" text-anchor="middle">Egress proxy</text>
        <path class="ln" d="M94 154 V198" marker-end="url(#f2l)"/>
        <text class="e" x="102" y="182">web UI</text>
        <path class="ln" d="M301 154 V198"/>

        <path class="chip" d="M24 198 H182 A8 8 0 0 0 198 198 H356 V412 H24 Z"/>
        <text class="mark" x="190" y="222" text-anchor="middle">BOOLEY SANDBOX</text>
        <text class="s2" x="190" y="237" text-anchor="middle">Docker container</text>
        <rect class="blk" x="40" y="248" width="300" height="42"/>
        <text class="t2" x="190" y="266" text-anchor="middle">Developer Agent</text>
        <text class="s2" x="190" y="282" text-anchor="middle">Claude Code or Codex</text>
        <rect class="blk" x="40" y="298" width="300" height="42"/>
        <text class="t2" x="190" y="316" text-anchor="middle">Project</text>
        <text class="s2" x="190" y="332" text-anchor="middle">RTL, testbenches</text>
        <rect class="blk" x="40" y="348" width="300" height="52"/>
        <text class="t2" x="190" y="369" text-anchor="middle">EDA tools</text>
        <text class="s2" x="190" y="387" text-anchor="middle">Verilator, Icarus, Yosys</text>

        <rect class="bx" x="24" y="450" width="200" height="50"/>
        <text class="t2" x="124" y="470" text-anchor="middle">Licensed EDA tools</text>
        <text class="s2" x="124" y="488" text-anchor="middle">installed outside the container</text>
        <path class="ln" d="M124 450 V412" marker-end="url(#f2l)"/>
        <text class="e" x="132" y="436">read-only</text>
      </svg>

      <svg class="dep-tall dep-tall--server" viewBox="0 40 390 656" role="img"
        aria-label="Server setup, in progress: your PC runs only a browser; one
        Booley Sandbox per user, the egress proxy, and licensed EDA tools run
        on a shared server.">
        <defs>
          <marker id="f2s" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="10" markerHeight="10" markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path class="ah" d="M0 1.5 L10 5 L0 8.5 z"/></marker>
        </defs>

        <rect class="mach" x="4" y="48" width="382" height="122"/>
        <text class="m" x="20" y="72">Your PC</text>
        <rect class="bx" x="24" y="96" width="140" height="46"/>
        <text class="t" x="94" y="116" text-anchor="middle">Browser</text>
        <text class="s2" x="94" y="133" text-anchor="middle">Booley UI</text>
        <text class="note" x="275" y="124"
          text-anchor="middle">Only the browser runs here.</text>

        <rect class="bx" x="236" y="184" width="130" height="40"/>
        <text class="t" x="301" y="209" text-anchor="middle">The Internet</text>

        <rect class="mach" x="4" y="240" width="382" height="450"/>
        <text class="m" x="20" y="264">Server</text>
        <rect class="wipbox" x="78" y="255" width="7" height="7"/>
        <text class="wip" x="91" y="264">In progress</text>
        <path class="ln" d="M94 142 V200 H170 V370" marker-end="url(#f2s)"/>
        <text class="e" x="102" y="193">SSH / tunnel</text>
        <path class="ln" d="M301 224 V280" marker-start="url(#f2s)" marker-end="url(#f2s)"/>
        <text class="e" x="293" y="256" text-anchor="end">LLM provider only</text>
        <rect class="bx" x="236" y="280" width="130" height="46"/>
        <text class="t" x="301" y="308" text-anchor="middle">Egress proxy</text>
        <path class="ln" d="M301 326 V370"/>

        <path class="chip ghost" d="M36 382 H194 A8 8 0 0 0 210 382 H368 V596 H36 Z"/>
        <path class="chip ghost" d="M30 376 H188 A8 8 0 0 0 204 376 H362 V590 H30 Z"/>
        <path class="chip" d="M24 370 H182 A8 8 0 0 0 198 370 H356 V584 H24 Z"/>
        <text class="e" x="24" y="364">One Sandbox per user</text>
        <text class="mark" x="190" y="394" text-anchor="middle">BOOLEY SANDBOX</text>
        <text class="s2" x="190" y="409" text-anchor="middle">Docker container</text>
        <rect class="blk" x="40" y="420" width="300" height="42"/>
        <text class="t2" x="190" y="438" text-anchor="middle">Developer Agent</text>
        <text class="s2" x="190" y="454" text-anchor="middle">Claude Code or Codex</text>
        <rect class="blk" x="40" y="470" width="300" height="42"/>
        <text class="t2" x="190" y="488" text-anchor="middle">Project</text>
        <text class="s2" x="190" y="504" text-anchor="middle">RTL, testbenches</text>
        <rect class="blk" x="40" y="520" width="300" height="52"/>
        <text class="t2" x="190" y="541" text-anchor="middle">EDA tools</text>
        <text class="s2" x="190" y="559" text-anchor="middle">Verilator, Icarus, Yosys</text>

        <rect class="bx" x="24" y="622" width="200" height="50"/>
        <text class="t2" x="124" y="642" text-anchor="middle">Licensed EDA tools</text>
        <text class="s2" x="124" y="660" text-anchor="middle">installed outside the container</text>
        <path class="ln" d="M124 622 V584" marker-end="url(#f2s)"/>
        <text class="e" x="132" y="608">read-only</text>
      </svg>
    </div>
    <figcaption id="fig2cap"><span class="dep__cap--local"><b>Figure 1.</b>
      Local setup: everything runs on your PC.</span><span
      class="dep__cap--server"><b>Figure 1.</b> Server setup (in progress,
      <a href="https://github.com/boldaxolotl/booley/issues/2586">#2586</a>):
      Sandboxes, agents, and EDA tools move to a shared server, one Sandbox per
      user. Your PC only runs a browser.</span> How the parts fit
      together: <a href="docs/architecture/">architecture</a>.</figcaption>
  </figure>
  <script>
    /* Figure 1's switch: set data-mode on the figure; CSS does the motion. */
    (function () {
      var fig = document.getElementById("fig2");
      var wide = fig.querySelector(".dep-wide");
      var labels = {
        local: wide.getAttribute("aria-label"),
        server: fig.querySelector(".dep-tall--server").getAttribute("aria-label")
      };
      var switcher = fig.querySelector(".dep__switch");
      switcher.hidden = false;
      switcher.addEventListener("click", function (event) {
        var button = event.target.closest("button");
        if (!button) return;
        var mode = button.dataset.mode;
        fig.dataset.mode = mode;
        wide.setAttribute("aria-label", labels[mode]);
        switcher.querySelectorAll("button").forEach(function (b) {
          b.setAttribute("aria-pressed", String(b === button));
        });
      });
    })();
  </script>

  <h2 class="sec" id="flows"><span class="n">3</span>Flow characteristics</h2>
  <div class="tbl">
    <p class="tbl__cap">Table 1. Booley Flows <span>(see <a href="https://github.com/boldaxolotl/booley/blob/main/docs/user/SUPPORTED-EDA-TOOLS.md">supported EDA tools</a> for versions)</span></p>
    <table>
      <thead><tr><th scope="col">Flow</th><th scope="col">Tools</th><th scope="col">Conditions and notes</th><th scope="col">Status</th></tr></thead>
      <tbody>
        <tr><td data-l="Flow" class="sym">sim</td><td data-l="Tools">Verilator, Icarus Verilog</td><td data-l="Conditions and notes">cocotb testbenches work as they are</td><td data-l="Status" class="st"><span class="st-ok">Supported</span></td></tr>
        <tr><td data-l="Flow" class="sym">lint</td><td data-l="Tools">Verilator, Verible</td><td data-l="Conditions and notes"></td><td data-l="Status" class="st"><span class="st-ok">Supported</span></td></tr>
        <tr><td data-l="Flow" class="sym">synth</td><td data-l="Tools">Yosys, OpenROAD</td><td data-l="Conditions and notes">Physical timing on Nangate45. A PPA estimate, not tape-out</td><td data-l="Status" class="st"><span class="st-ok">Supported</span></td></tr>
        <tr><td data-l="Flow" class="sym">fpga</td><td data-l="Tools">AMD Vivado 2025.2</td><td data-l="Conditions and notes">From your own licensed install, not included in the container</td><td data-l="Status" class="st"><span class="st-ok">Supported</span></td></tr>
        <tr><td data-l="Flow" class="sym">bwave</td><td data-l="Tools">Booley B-Wave</td><td data-l="Conditions and notes">Waveform queries for the agent and scoped waveform views in Booley UI’s preview panel</td><td data-l="Status" class="st"><span class="st-ok">Supported</span></td></tr>
        <tr><td data-l="Flow" class="sym">sim</td><td data-l="Tools">Synopsys VCS, Cadence Xcelium</td><td data-l="Conditions and notes"></td><td data-l="Status" class="st"><span class="st-wip">In progress</span></td></tr>
      </tbody>
    </table>
  </div>

  <h2 class="sec" id="limitations"><span class="n">4</span>Absolute maximum ratings</h2>
  <div class="tbl amr">
    <p class="tbl__cap">Table 2. Limits of use</p>
    <table>
      <thead><tr><th scope="col">Parameter</th><th scope="col">Rating</th><th scope="col">Notes</th></tr></thead>
      <tbody>
        <tr><td data-l="Parameter">Architecture and design decisions</td><td data-l="Rating">Made by you</td><td data-l="Notes">Booley will not design hardware for you. You write the architecture and specs; it handles the grunt work.</td></tr>
        <tr><td data-l="Parameter">Operator experience</td><td data-l="Rating">Digital design required</td><td data-l="Notes">Booley assumes you can read RTL, judge a waveform, and know what a sane result looks like.</td></tr>
        <tr><td data-l="Parameter">HDL input</td><td data-l="Rating">SystemVerilog, Verilog</td><td data-l="Notes">VHDL and UVM are not supported.</td></tr>
        <tr><td data-l="Parameter">User interface</td><td data-l="Rating">Booley UI in your browser</td><td data-l="Notes">Agent threads, terminals and the Dashboard run in Booley UI, the web interface the Sandbox serves (built on open-source <a href="https://github.com/pingdotgg/t3code">T3 Code</a>).</td></tr>
        <tr><td data-l="Parameter">Setup effort</td><td data-l="Rating">Once per project</td><td data-l="Notes">Complex flows or heavy licensed tools may need project-specific work. Every later session builds on it.</td></tr>
        <tr><td data-l="Parameter">Maturity</td><td data-l="Rating">Work in progress</td><td data-l="Notes">Expect occasional bugs and rough edges in the UI.</td></tr>
      </tbody>
    </table>
    <p class="amr__fine">Operating beyond these ratings will not damage your silicon, but it will waste your afternoon.</p>
  </div>

  <h2 class="sec" id="application-notes"><span class="n">5</span>Application notes</h2>
  <article class="an">
    <div class="an__txt">
      <p class="an__id">AN-001</p>
      <h3 class="an__t"><a href="blog/harness-matters/">Why AI agents struggle with RTL debugging, and what helps</a></h3>
      <p>In <span class="term" tabindex="0">Caliptra<span class="term__tip" role="tooltip">A large open-source system on chip from CHIPS Alliance. It is a hardware root of trust: a security block with its own RISC-V processor and firmware.</span></span>, an agent found a RISC-V processor bug within minutes, then spent most of an hour reproducing it. Invisible internal signals and long-running simulations explain much of that time; tools aimed at them, plus a repeatable build, cut it from 56 minutes to 21.</p>
      <p class="an__meta">boldaxolotl, 16 October 2026. <a href="blog/harness-matters/">Read the application note</a></p>
    </div>
    <div class="an__fig" aria-label="Mean completion time per bug fix">
      <div class="minibar">
        <div class="minibar__row"><span>With Booley</span><div class="minibar__bar b" style="width:38.2%">21.3 min</div></div>
        <div class="minibar__row"><span>Claude Code alone</span><div class="minibar__bar" style="width:100%">55.8 min</div></div>
        <p class="minibar__cap">Mean completion time, ten trials per setup.</p>
      </div>
    </div>
  </article>

  <h2 class="sec" id="how-it-is-built"><span class="n">6</span>How it is built</h2>
  <div class="detail">
    <p>I designed Booley and maintain it as a hardware engineer, not a career
    software engineer. Claude and Codex wrote its first-party code, but this is
    not vibe-coding: I define the architecture and specifications, weigh
    tradeoffs, review plans and code, and make the final engineering
    decisions.</p>
    <p>Every change goes through separate agent and human reviews, with isolated branches, type checking, linting, automated tests, coverage requirements, and CI (<a href="https://github.com/boldaxolotl/Booley/blob/main/docs/internals/CODING_PRINCIPLES.md">coding principles</a>). Reviews from experienced software engineers are especially welcome.</p>
  </div>
