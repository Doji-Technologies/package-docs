// Doji theme on top of the docfx modern template. Shared by all packages, see prepare_docfx.py.

const LANGUAGES = {
  csharp: "C#", cs: "C#", json: "JSON", python: "Python", py: "Python",
  bash: "Shell", sh: "Shell", shell: "Shell", powershell: "PowerShell", ps1: "PowerShell",
  yaml: "YAML", yml: "YAML", xml: "XML", html: "HTML", hlsl: "HLSL", js: "JavaScript", javascript: "JavaScript",
};

// Name the language in the header bar of each code block (main.css shows data-lang).
function labelCodeBlocks() {
  for (const code of document.querySelectorAll("article pre > code")) {
    const match = /(?:^|\s)lang-(\S+)/.exec(code.className);
    const name = match ? (LANGUAGES[match[1].toLowerCase()] ?? match[1]) : "";
    code.parentElement.dataset.lang = name || "Code";
  }
}

export default {
  start: labelCodeBlocks,
};
