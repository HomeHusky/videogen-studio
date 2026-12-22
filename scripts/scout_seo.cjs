const fs = require("node:fs");
const root = "../.tools/youtube-automation-agent";
const { SEOOptimizerAgent } = require(root + "/agents/seo-optimizer-agent");
const { ContentStrategyAgent } = require(root + "/agents/content-strategy-agent");
const { assertValidYouTubeMetadata } = require(root + "/utils/youtube-metadata-validator");

async function prepare() {
  const plan = JSON.parse(fs.readFileSync("episode.json", "utf8"));
  const research = JSON.parse(fs.readFileSync("research.json", "utf8"));
  const planner = new ContentStrategyAgent(null, { allowEnvFallback: false });
  const ideas = planner.normalizeAutonomousPlan(plan.ideas, {
    default_format: "explainer", default_length: "short"
  }, 3, { sourceCatalog: research.stories });
  if (ideas.length !== 3 || ideas.some(i => !i.sourceUrls.length || !i.angle || !i.rationale)
      || ideas[0].topic !== plan.topic || !ideas[0].sourceUrls.some(u => plan.sources.includes(u))) {
    throw Error("Provide three distinct sourced ideas, with the selected topic first");
  }
  const seo = new SEOOptimizerAgent(null, { allowEnvFallback: false });
  const strategy = {
    topic: plan.topic, keywords: plan.tags, angle: plan.description,
    researchSources: plan.sources.map(url => ({ url }))
  };
  const script = { title: plan.title, hook: { text: plan.lines[0] } };
  const metadata = assertValidYouTubeMetadata({
    title: await seo.optimizeTitle(plan.title),
    description: await seo.generateDescription(script, strategy),
    tags: await seo.generateTags(script, strategy),
    defaultLanguage: "vi", defaultAudioLanguage: "vi"
  });
  const hashtags = await seo.generateHashtags(strategy);
  fs.writeFileSync("youtube.json", JSON.stringify({ ideas, ...metadata, hashtags }, null, 2));
}
prepare().catch(err => { console.error(err.message); process.exitCode = 1; });
