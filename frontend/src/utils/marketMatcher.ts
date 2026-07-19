import type { Market, MarketMatchMap, SuggestedCandidate, SuggestedMatch } from "../types";

const MIN_SCORE = 0.28;
const MAX_CANDIDATES_PER_TOKEN = 400;
const MAX_CANDIDATES_PER_MARKET = 12;
const SEARCH_STRUCTURED_PREFIXES = [
  "entity:",
  "combo:",
  "prop:",
  "period:",
  "signature:",
  "score:",
  "score-signature:",
  "score-winner:",
  "stage:",
  "tie:",
];

type MarketKind =
  | "exact_score"
  | "both_teams_score"
  | "no_goal"
  | "player_goal"
  | "player_assist"
  | "player_first_goal"
  | "player_start"
  | "top_scorer"
  | "total"
  | "spread"
  | "draw"
  | "winner"
  | "advance"
  | "advancement_method"
  | "elimination"
  | "delay"
  | "best_host"
  | "host"
  | "regional_winner"
  | "tournament"
  | "generic";

type MarketDomain =
  | "sports_soccer"
  | "sports_broadcast"
  | "sports_stat"
  | "politics_election"
  | "entertainment_boxoffice"
  | "entertainment_release"
  | "economy_rates"
  | "commodity_gas"
  | "generic";

const STOP_WORDS = new Set([
  "a",
  "an",
  "after",
  "and",
  "are",
  "before",
  "be",
  "by",
  "criteria",
  "data",
  "de",
  "dec",
  "december",
  "del",
  "el",
  "en",
  "for",
  "fifa",
  "from",
  "get",
  "gets",
  "if",
  "in",
  "into",
  "made",
  "la",
  "las",
  "lo",
  "los",
  "market",
  "match",
  "mens",
  "note",
  "of",
  "once",
  "on",
  "or",
  "para",
  "que",
  "quien",
  "reported",
  "resolve",
  "resolved",
  "resolves",
  "resolution",
  "scheduled",
  "soccer",
  "the",
  "this",
  "to",
  "yes",
  "will",
  "with",
  "world",
]);

const LOW_SIGNAL_TOKENS = new Set([
  "ask",
  "available",
  "bid",
  "calendar",
  "close",
  "column",
  "contract",
  "cup",
  "candidate",
  "candidates",
  "date",
  "dates",
  "election",
  "elections",
  "event",
  "fifa",
  "general",
  "highest",
  "match",
  "made",
  "mens",
  "originally",
  "president",
  "presidential",
  "public",
  "scheduled",
  "soccer",
  "source",
  "target",
  "world",
]);

const KIND_WORDS = new Set([
  "advance",
  "advances",
  "champion",
  "eliminated",
  "elimination",
  "final",
  "handicap",
  "host",
  "hosts",
  "performing",
  "over",
  "qualify",
  "score",
  "spread",
  "total",
  "under",
  "win",
  "winner",
]);

interface ExactScore {
  home: string | null;
  away: string | null;
  homeScore: number;
  awayScore: number;
  winner: string | "draw" | null;
  signature: string;
}

type TiePolicy = "single_winner_tiebreak" | "fractional_tie_payout" | null;

const PHRASE_ALIASES: Array<[RegExp, string]> = [
  [/\bu\s*s\s*a\b/g, "usa"],
  [/\bu\s*s\b/g, "usa"],
  [/\bu\s*s\s*wnt\b/g, "usa"],
  [/\bunited states(?: of america)?\b/g, "usa"],
  [/\bamerica\b/g, "usa"],
  [/\bbosnia and herzegovina\b/g, "bosnia"],
  [/\bdr congo\b/g, "congo"],
  [/\bcongo dr\b/g, "congo"],
  [/\bdemocratic republic of congo\b/g, "congo"],
  [/\bcote d ivoire\b/g, "ivory coast"],
  [/\bkorea republic\b/g, "south korea"],
  [/\bkorea south\b/g, "south korea"],
  [/\bkorea dpr\b/g, "north korea"],
  [/\bkorea north\b/g, "north korea"],
  [/\bbox office\b/g, "boxoffice"],
];

const COUNTRY_ALIASES: Array<[RegExp, string]> = [
  [/\busa\b/g, "usa"],
  [/\bunited states\b/g, "usa"],
  [/\bargentina\b/g, "argentina"],
  [/\bfrance\b/g, "france"],
  [/\bspain\b/g, "spain"],
  [/\bengland\b/g, "england"],
  [/\bbrazil\b/g, "brazil"],
  [/\bgermany\b/g, "germany"],
  [/\bportugal\b/g, "portugal"],
  [/\bnetherlands\b/g, "netherlands"],
  [/\bbelgium\b/g, "belgium"],
  [/\bitaly\b/g, "italy"],
  [/\bmexico\b/g, "mexico"],
  [/\bcanada\b/g, "canada"],
  [/\bmorocco\b/g, "morocco"],
  [/\bcroatia\b/g, "croatia"],
  [/\becuador\b/g, "ecuador"],
  [/\begypt\b/g, "egypt"],
  [/\bcongo\b/g, "congo"],
  [/\bparaguay\b/g, "paraguay"],
  [/\bcape verde\b/g, "cape_verde"],
  [/\bcolombia\b/g, "colombia"],
  [/\bivory coast\b/g, "ivory_coast"],
  [/\bsenegal\b/g, "senegal"],
  [/\buruguay\b/g, "uruguay"],
  [/\bjapan\b/g, "japan"],
  [/\bsouth korea\b/g, "south_korea"],
  [/\bnorth korea\b/g, "north_korea"],
  [/\baustralia\b/g, "australia"],
  [/\bnorway\b/g, "norway"],
  [/\balgeria\b/g, "algeria"],
  [/\bswitzerland\b/g, "switzerland"],
  [/\baustria\b/g, "austria"],
  [/\bsouth africa\b/g, "south_africa"],
  [/\bghana\b/g, "ghana"],
  [/\btunisia\b/g, "tunisia"],
  [/\bdenmark\b/g, "denmark"],
  [/\bsweden\b/g, "sweden"],
  [/\bpoland\b/g, "poland"],
  [/\bchile\b/g, "chile"],
  [/\bnigeria\b/g, "nigeria"],
  [/\bturkey\b/g, "turkey"],
  [/\bscotland\b/g, "scotland"],
  [/\bnew zealand\b/g, "new_zealand"],
  [/\bsaudi arabia\b/g, "saudi_arabia"],
  [/\biran\b/g, "iran"],
  [/\buzbekistan\b/g, "uzbekistan"],
  [/\bcosta rica\b/g, "costa_rica"],
  [/\bpanama\b/g, "panama"],
  [/\bqatar\b/g, "qatar"],
];

const COUNTRY_TOKENS = new Set(COUNTRY_ALIASES.map(([, entity]) => entity));

interface IndexedMarket {
  market: Market;
  key: string;
  tokens: Set<string>;
  coreTokens: Set<string>;
  tokenList: string[];
  searchTokens: Set<string>;
  domain: MarketDomain;
  kind: MarketKind;
  line: number | null;
  exactScore: ExactScore | null;
  tiePolicy: TiePolicy;
  matchup: [string, string] | null;
  propositionTags: Set<string>;
  stages: Set<string>;
  periods: Set<string>;
  subjects: Set<string>;
  coreSubjects: Set<string>;
  structuredTokens: Set<string>;
  endTime: number | null;
}

interface CandidatePair {
  poly: IndexedMarket;
  kalshi: IndexedMarket;
  score: number;
  tier: SuggestedCandidate["tier"];
  sharedTerms: string[];
  reasons: string[];
}

export function getMarketKey(market: Market): string {
  return `${market.source}:${market.id}`;
}

export function getPairKey(polyId: string, kalshiId: string): string {
  return `${polyId}::${kalshiId}`;
}

export function findSuggestedMatches(
  polymarkets: Market[],
  kalshiMarkets: Market[],
): MarketMatchMap {
  const polyIndexed = polymarkets.map(indexMarket);
  const kalshiIndexed = kalshiMarkets.map(indexMarket);
  const kalshiByToken = buildTokenIndex(kalshiIndexed);
  const kalshiByKey = new Map(kalshiIndexed.map((market) => [market.key, market]));
  const pairs: CandidatePair[] = [];

  for (const poly of polyIndexed) {
    const candidateKeys = new Set<string>();

    for (const token of poly.searchTokens) {
      const candidates = kalshiByToken.get(token);
      if (!candidates || candidates.length > MAX_CANDIDATES_PER_TOKEN) continue;
      candidates.forEach((candidate) => candidateKeys.add(candidate.key));
    }

    for (const key of candidateKeys) {
      const kalshi = kalshiByKey.get(key);
      if (!kalshi) continue;

      const scored = scorePair(poly, kalshi);
      if (scored.score >= MIN_SCORE) {
        pairs.push({ poly, kalshi, ...scored });
      }
    }
  }

  pairs.sort((a, b) => b.score - a.score);
  return buildMatchMap(pairs);
}

export function excludeSuggestedPairs(
  matches: MarketMatchMap,
  excludedPairIds: Set<string>,
  excludedMarketKeys: Set<string> = new Set(),
): MarketMatchMap {
  if (excludedPairIds.size === 0 && excludedMarketKeys.size === 0) return matches;

  const filtered: MarketMatchMap = {};
  for (const [key, match] of Object.entries(matches)) {
    if (excludedMarketKeys.has(key)) continue;

    const candidates = match.candidates.filter((candidate) => {
      if (excludedPairIds.has(candidate.pairKey)) return false;
      return !excludedMarketKeys.has(`${candidate.peerSource}:${candidate.peerId}`);
    });
    if (candidates.length === 0) continue;

    if (candidates.length === match.candidates.length) {
      filtered[key] = match;
      continue;
    }

    const top = candidates[0]!;
    filtered[key] = {
      ...match,
      score: top.score,
      peerId: top.peerId,
      peerTitle: top.peerTitle,
      peerSource: top.peerSource,
      sharedTerms: top.sharedTerms,
      candidates,
    };
  }
  return filtered;
}

function indexMarket(market: Market): IndexedMarket {
  const normalized = normalizeText(
    [market.title, market.event_title, market.category, market.rules, market.outcomes?.join(" ")]
      .filter(Boolean)
      .join(" "),
  );
  const title = normalizeText(`${market.title} ${market.event_title ?? ""}`);
  const coreText = normalizeText([market.title, market.event_title, market.category].filter(Boolean).join(" "));
  const coreTokenList = tokenize(coreText);
  const coreTokens = new Set(coreTokenList);
  const tokenList = tokenize(normalized);
  const tokens = new Set(tokenList);
  const matchup = extractMatchup(title) ?? extractMatchup(normalized);
  const coreSubjects = extractSubjects(title, coreTokenList, matchup);
  const subjects = extractSubjects(title, tokenList, matchup);
  const domain = classifyDomain(coreText, normalized);
  const kind = classifyKind(title, normalized);
  const line = extractLine(title) ?? extractLine(normalized);
  const exactScore = extractExactScore(title, normalized, matchup);
  const tiePolicy = extractTiePolicy(normalized);
  const propositionTags = extractPropositionTags(title, normalized, kind, matchup);
  const stages = extractStages(normalized);
  const periods = extractPeriods(normalized);
  const structuredTokens = extractStructuredTokens(normalized, kind, exactScore, tiePolicy, propositionTags, stages, periods);
  const searchTokens = new Set<string>([
    ...coreTokenList.filter((token) => !KIND_WORDS.has(token) && !LOW_SIGNAL_TOKENS.has(token)),
    ...coreSubjects,
    ...searchableStructuredTokens(structuredTokens),
  ]);
  if (line !== null) searchTokens.add(`line:${line}`);
  if (tiePolicy) searchTokens.add(`tie:${tiePolicy}`);
  if (exactScore) {
    searchTokens.add(`score:${exactScore.homeScore}-${exactScore.awayScore}`);
    searchTokens.add(`score-signature:${exactScore.signature}`);
  }

  return {
    market,
    key: getMarketKey(market),
    tokens,
    coreTokens,
    tokenList,
    searchTokens,
    domain,
    kind,
    line,
    exactScore,
    tiePolicy,
    matchup,
    propositionTags,
    stages,
    periods,
    subjects,
    coreSubjects,
    structuredTokens,
    endTime: parseEndTime(market.end_date),
  };
}

function searchableStructuredTokens(tokens: Set<string>): string[] {
  return [...tokens].filter((token) =>
    SEARCH_STRUCTURED_PREFIXES.some((prefix) => token.startsWith(prefix)),
  );
}

function buildTokenIndex(markets: IndexedMarket[]): Map<string, IndexedMarket[]> {
  const index = new Map<string, IndexedMarket[]>();

  for (const market of markets) {
    for (const token of market.searchTokens) {
      const current = index.get(token) ?? [];
      current.push(market);
      index.set(token, current);
    }
  }

  return index;
}

function scorePair(poly: IndexedMarket, kalshi: IndexedMarket) {
  const sharedTerms = meaningfulSharedTerms(poly.coreTokens, kalshi.coreTokens);
  const subjectScore = setSimilarity(poly.coreSubjects, kalshi.coreSubjects);
  const tokenScore = setSimilarity(poly.coreTokens, kalshi.coreTokens);
  const structuredScore = setSimilarity(
    new Set(searchableStructuredTokens(poly.structuredTokens)),
    new Set(searchableStructuredTokens(kalshi.structuredTokens)),
  );
  const containmentScore =
    Math.min(poly.coreTokens.size, kalshi.coreTokens.size) > 0
      ? sharedTerms.length / Math.min(poly.coreTokens.size, kalshi.coreTokens.size)
      : 0;
  const dateScore = closeDateScore(poly.endTime, kalshi.endTime);
  const kindScore = kindCompatibility(poly.kind, kalshi.kind);
  const lineScore = lineCompatibility(poly.line, kalshi.line, poly.kind, kalshi.kind);
  const exactScoreScore = exactScoreCompatibility(poly.exactScore, kalshi.exactScore);
  const tiePolicyScore = tiePolicyCompatibility(poly.tiePolicy, kalshi.tiePolicy);
  const matchupScore = matchupCompatibility(poly.matchup, kalshi.matchup);
  const propositionScore = setSimilarity(poly.propositionTags, kalshi.propositionTags);
  const stageScore = setSimilarity(poly.stages, kalshi.stages);
  const periodScore = setSimilarity(poly.periods, kalshi.periods);
  const entityMatch = sharedPrefixed(poly.structuredTokens, kalshi.structuredTokens, "entity:").length > 0;
  const competitionMatch = sharedPrefixed(poly.structuredTokens, kalshi.structuredTokens, "competition:").length > 0;
  const signatureMatch = sharedPrefixed(poly.structuredTokens, kalshi.structuredTokens, "signature:").length > 0;
  const hasMatchupAnchor = Boolean(poly.matchup && kalshi.matchup && matchupScore >= 0.75);
  const hasStructuredAnchor = signatureMatch || exactScoreScore >= 0.95 || (entityMatch && competitionMatch) || hasMatchupAnchor;
  const hasCoreAnchor = sharedTerms.length >= 2 || (sharedTerms.length >= 1 && subjectScore >= 0.18);

  const rawScore = clamp01(
    structuredScore * 0.3
    + subjectScore * 0.28
    + tokenScore * 0.2
    + containmentScore * 0.1
    + dateScore * 0.03
    + kindScore * 0.04
    + lineScore * 0.03
    + propositionScore * 0.14
    + stageScore * 0.04
    + periodScore * 0.04
    + (hasMatchupAnchor ? matchupScore * 0.08 : 0)
    + exactScoreScore * 0.22
    + tiePolicyScore * 0.08
    + (signatureMatch ? 0.18 : 0)
    + (entityMatch && competitionMatch ? 0.1 : 0),
  );
  const anchoredScore = hasCoreAnchor || hasStructuredAnchor ? rawScore : Math.min(rawScore, 0.18);
  const score = clampIncompatiblePairScore(
    poly,
    kalshi,
    anchoredScore,
    exactScoreScore,
    tiePolicyScore,
    entityMatch,
    competitionMatch,
  );

  const reasons = [
    exactScoreScore >= 0.95 ? "same exact scoreline" : "",
    poly.exactScore && kalshi.exactScore && exactScoreScore < 0.9 ? "different exact scoreline" : "",
    tiePolicyScore === 1 ? "same tie policy" : "",
    poly.tiePolicy && kalshi.tiePolicy && tiePolicyScore === 0 ? "different tie policy" : "",
    signatureMatch ? "same structured proposition" : "",
    propositionScore >= 0.8 ? "same proposition tag" : "",
    stageScore >= 0.8 ? "same stage" : "",
    periodScore >= 0.8 ? "same time period" : "",
    competitionMatch ? "same competition" : "",
    entityMatch ? "same entity" : "",
    subjectScore >= 0.4 ? "shared subject" : "",
    matchupScore >= 0.75 ? "same matchup" : "",
    kindScore >= 0.8 ? `${poly.kind} market` : kindScore >= 0.35 ? "related proposition" : "",
    lineScore >= 0.9 && poly.line !== null ? `same line ${poly.line}` : "",
    dateScore >= 0.7 ? "near close date" : "",
  ].filter(Boolean);

  return {
    score,
    tier: tierForScore(score),
    sharedTerms: sharedTerms.slice(0, 8),
    reasons,
  };
}


function buildMatchMap(pairs: CandidatePair[]): MarketMatchMap {
  const map: MarketMatchMap = {};
  const colors = new Map<string, number>();
  let colorCount = 0;

  for (const pair of pairs) {
    if (!colors.has(pair.poly.key)) {
      colors.set(pair.poly.key, colorCount % 8);
      colorCount += 1;
    }
    addCandidate(map, colors, colorCount, pair.poly, pair.kalshi, pair);
    if (!colors.has(pair.kalshi.key)) {
      colors.set(pair.kalshi.key, colorCount % 8);
      colorCount += 1;
    }
    addCandidate(map, colors, colorCount, pair.kalshi, pair.poly, pair);
  }

  for (const match of Object.values(map)) {
    match.candidates.sort((a, b) => b.score - a.score);
    match.candidates = match.candidates.slice(0, MAX_CANDIDATES_PER_MARKET);
    const top = match.candidates[0];
    if (top) {
      match.peerId = top.peerId;
      match.peerTitle = top.peerTitle;
      match.peerSource = top.peerSource;
      match.score = top.score;
      match.sharedTerms = top.sharedTerms;
    }
  }

  return map;
}

function addCandidate(
  map: MarketMatchMap,
  colors: Map<string, number>,
  colorCount: number,
  source: IndexedMarket,
  peer: IndexedMarket,
  pair: CandidatePair,
) {
  let colorIndex = colors.get(source.key);
  if (colorIndex === undefined) {
    colorIndex = colorCount % 8;
    colors.set(source.key, colorIndex);
  }
  const existing = map[source.key] ?? buildEmptyMatch(source, peer, pair, colorIndex);
  const poly = source.market.source === "polymarket" ? source.market : peer.market;
  const kalshi = source.market.source === "kalshi" ? source.market : peer.market;
  const candidate: SuggestedCandidate = {
    pairKey: getPairKey(poly.id, kalshi.id),
    peerId: peer.market.id,
    peerTitle: peer.market.title,
    peerSource: peer.market.source,
    score: pair.score,
    tier: pair.tier,
    reasons: pair.reasons,
    sharedTerms: pair.sharedTerms,
  };
  if (!existing.candidates.some((item) => item.pairKey === candidate.pairKey)) {
    existing.candidates.push(candidate);
  }
  map[source.key] = existing;
}

function buildEmptyMatch(
  source: IndexedMarket,
  peer: IndexedMarket,
  pair: CandidatePair,
  colorIndex: number,
): SuggestedMatch {
  return {
    groupId: `suggested-${source.key}`,
    colorIndex,
    score: pair.score,
    peerId: peer.market.id,
    peerTitle: peer.market.title,
    peerSource: peer.market.source,
    sharedTerms: pair.sharedTerms,
    candidates: [],
  };
}

function classifyKind(title: string, fullText: string): MarketKind {
  const titleKind = classifyKindFromText(title);
  if (titleKind !== "generic") return titleKind;
  return classifyKindFromText(`${title} ${fullText}`);
}

function classifyDomain(coreText: string, fullText: string): MarketDomain {
  const text = `${coreText} ${fullText}`;
  if (/\b(announcer|announcers|commentator|commentators|play by play|broadcast)\b/.test(text)) {
    return "sports_broadcast";
  }
  if (/\b(corners?|corner kicks?|yellow cards?|red cards?|bookings?|shots on goal)\b/.test(text)) {
    return "sports_stat";
  }
  if (/\b(fifa|world cup|soccer|football match|vs|versus)\b/.test(text)) {
    return "sports_soccer";
  }
  if (/\b(presidential election|president|election|ballot|first round|runoff)\b/.test(text)) {
    return "politics_election";
  }
  if (/\b(federal reserve|fed|interest rates?|rate cuts?|target federal funds)\b/.test(text)) {
    return "economy_rates";
  }
  if (/\b(gas prices?|regular gas|gasoline)\b/.test(text)) {
    return "commodity_gas";
  }
  if (/\b(boxoffice|gross|grosses|grossing|top movie|top gross|calendar gross)\b/.test(text)) {
    return "entertainment_boxoffice";
  }
  if (/\b(movie|film|released|release|theatrical|streaming|dvd|blu-ray|media)\b/.test(text)) {
    return "entertainment_release";
  }
  return "generic";
}

function classifyKindFromText(text: string): MarketKind {
  if (/\b(exact score|correct score|final score|score be)\b/.test(text) && /\b\d{1,2}\s*-\s*\d{1,2}\b/.test(text)) {
    return "exact_score";
  }
  if (/\b(delay|delayed|weather delay|weather)\b/.test(text) && /\b(delay|delayed|postponed due to weather)\b/.test(text)) {
    return "delay";
  }
  if (/\b(no goal|no goals|goalless|0\s*-\s*0)\b/.test(text) && /\b(scored?|score|final score)\b/.test(text)) return "no_goal";
  if (/\bboth teams (?:to )?score\b|\bbtts\b/.test(text)) return "both_teams_score";
  if (/\b(first goalscorer|first goal scorer|score the first goal|records? the first goal)\b/.test(text)) return "player_first_goal";
  if (/\b(starts?|starter|starting lineup|starting line up)\b/.test(text)) return "player_start";
  if (/\b(assists?|records? \d+\+? assists?)\b/.test(text)) return "player_assist";
  if (/\b(top goalscorer|golden boot|lead .* goals|most goals)\b/.test(text)) return "top_scorer";
  if (/\b(records?|scores?|score)\s+(?:at least\s+)?\d+\+?\s+goals?\b|\b\d+\+\s+goals?\b/.test(text)) return "player_goal";
  if (/\bwins?\s+by\s+(?:more than|at least)?\s*\d+(?:\.\d+)?\s+goals?\b/.test(text)) return "spread";
  if (/\b(o u|over under|total|totals|over|under)\b/.test(text)) return "total";
  if (/\b(spread|handicap|point spread|run line|puck line)\b/.test(text)) return "spread";
  if (/\bdraw\b|\bend in a draw\b|\btie game\b/.test(text)) return "draw";
  if (/\b(best performing host|furthest advancing host|host nation)\b/.test(text)) return "best_host";
  if (/\bannounced as (?:a )?hosts?\b|\bwho will host\b|\bhost for the\b/.test(text)) return "host";
  if (/\bwinner of\b.*\bcome from\b|\bcome from\b.*\bwinner\b/.test(text)) return "regional_winner";
  if (/\b(eliminated|elimination|knocked out|fail to advance|not advance)\b/.test(text)) return "elimination";
  if (/\b(advance|advances|advancing|qualify|qualifies|victory)\b/.test(text) && /\b(extra time|penalt(?:y|ies)|shootout|regulation time)\b/.test(text)) {
    return "advancement_method";
  }
  if (/\b(to advance|advance to|advances|advancing|qualify|qualifies)\b/.test(text)) return "advance";
  if (/\b(winner|moneyline|beat|beats|defeat|defeats|win)\b/.test(text)) return "winner";
  if (/\b(champion|championship|world cup)\b/.test(text) && !extractMatchup(text)) return "tournament";
  return "generic";
}

function extractStructuredTokens(
  text: string,
  kind: MarketKind,
  exactScore: ExactScore | null,
  tiePolicy: TiePolicy,
  propositionTags: Set<string>,
  stages: Set<string>,
  periods: Set<string>,
): Set<string> {
  const tokens = new Set<string>();
  const years = [...text.matchAll(/\b(20[2-9][0-9])\b/g)].map((match) => match[1]);
  const entities = extractEntities(text);
  const competitions = extractCompetitions(text);
  const gender = extractGender(text, competitions);

  years.forEach((year) => tokens.add(`year:${year}`));
  entities.forEach((entity) => tokens.add(`entity:${entity}`));
  competitions.forEach((competition) => tokens.add(`competition:${competition}`));
  if (gender) tokens.add(`gender:${gender}`);
  if (tiePolicy) tokens.add(`tie:${tiePolicy}`);
  propositionTags.forEach((tag) => tokens.add(`prop:${tag}`));
  stages.forEach((stage) => tokens.add(`stage:${stage}`));
  periods.forEach((period) => tokens.add(`period:${period}`));
  if (exactScore) {
    tokens.add(`score:${exactScore.homeScore}-${exactScore.awayScore}`);
    tokens.add(`score-signature:${exactScore.signature}`);
    if (exactScore.winner) tokens.add(`score-winner:${exactScore.winner}`);
  }

  for (const competition of competitions) {
    for (const entity of entities) {
      tokens.add(`combo:${competition}:${entity}`);
      for (const year of years) {
        tokens.add(`combo:${competition}:${entity}:${year}`);
        tokens.add(`signature:${competition}:${entity}:${year}:${kind}:${gender || "any"}`);
        if (exactScore) {
          tokens.add(`signature:${competition}:${entity}:${year}:${kind}:${exactScore.signature}`);
        }
      }
    }
  }

  return tokens;
}

function extractEntities(text: string): string[] {
  const entities: string[] = [];
  for (const [pattern, entity] of COUNTRY_ALIASES) {
    if (pattern.test(text) && !entities.includes(entity)) {
      entities.push(entity);
    }
    pattern.lastIndex = 0;
  }
  return entities;
}

function extractEntitiesInOrder(text: string): string[] {
  const found: Array<{ entity: string; index: number }> = [];
  for (const [pattern, entity] of COUNTRY_ALIASES) {
    const match = pattern.exec(text);
    if (match && !found.some((item) => item.entity === entity)) {
      found.push({ entity, index: match.index });
    }
    pattern.lastIndex = 0;
  }
  return found.sort((a, b) => a.index - b.index).map((item) => item.entity);
}

function extractCompetitions(text: string): string[] {
  const competitions: string[] = [];
  if (/\b(?:fifa\s+)?(?:men s\s+|mens\s+)?world cup\b/.test(text)) {
    competitions.push("world_cup");
  }
  if (/\bwomen s world cup\b|\bwomens world cup\b/.test(text)) {
    competitions.push("womens_world_cup");
  }
  if (/\bworld cup\b/.test(text) && !competitions.includes("world_cup")) {
    competitions.push("world_cup");
  }
  if (/\bus open\b/.test(text)) {
    competitions.push("us_open");
  }
  if (/\bfrench open\b|\broland garros\b/.test(text)) {
    competitions.push("french_open");
  }
  if (/\bwimbledon\b/.test(text)) {
    competitions.push("wimbledon");
  }
  return competitions;
}

function extractGender(text: string, competitions: string[]): string | null {
  if (/\bwomen\b|\bwomen s\b|\bwomens\b|\bfemale\b/.test(text)) return "women";
  if (/\bmen\b|\bmen s\b|\bmens\b|\bmale\b/.test(text)) return "men";
  if (competitions.includes("world_cup") && !competitions.includes("womens_world_cup")) return "men";
  return null;
}

function extractMatchup(text: string): [string, string] | null {
  const match = text.match(
    /\b(.{2,80}?)\s+(?:vs?\.?|versus|at|@)\s+(.{2,80}?)(?=\s+(?:winner|moneyline|to advance|advance|o u|over under|total|totals|spread|handicap|first half|second half|will|market)\b|[:?]|\s+-\s+|$)/,
  );
  if (!match?.[1] || !match[2]) return null;
  const leftEntities = extractEntitiesInOrder(match[1]);
  const rightEntities = extractEntitiesInOrder(match[2]);
  if (leftEntities.length > 0 && rightEntities.length > 0) {
    const leftEntity = leftEntities[leftEntities.length - 1]!;
    const rightEntity = rightEntities[0]!;
    if (leftEntity !== rightEntity) return [leftEntity, rightEntity];
  }
  const left = cleanupEntity(match[1]);
  const right = cleanupEntity(match[2]);
  if (!left || !right || left === right) return null;
  return [left, right];
}

function extractExactScore(
  title: string,
  fullText: string,
  matchup: [string, string] | null,
): ExactScore | null {
  const relevant = /\b(exact score|correct score|final score|score be)\b/.test(title)
    ? title
    : /\b(exact score|correct score|final score|score be)\b/.test(fullText)
      ? fullText
      : "";
  if (!relevant) return null;

  const scoreMatch = relevant.match(/\b(\d{1,2})\s*-\s*(\d{1,2})\b/);
  if (!scoreMatch?.[1] || !scoreMatch[2]) return null;
  const firstScore = Number(scoreMatch[1]);
  const secondScore = Number(scoreMatch[2]);
  if (!Number.isFinite(firstScore) || !Number.isFinite(secondScore)) return null;

  const titleEntities = extractEntitiesInOrder(title);
  const allEntities = extractEntitiesInOrder(fullText);
  const teams = matchup ?? (allEntities.length >= 2 ? [allEntities[0]!, allEntities[1]!] as [string, string] : null);
  const winner = extractScoreWinner(title, firstScore, secondScore);

  if (teams) {
    const [home, away] = teams;
    let homeScore = firstScore;
    let awayScore = secondScore;
    if (winner && winner !== "draw") {
      if (winner === away) {
        homeScore = secondScore;
        awayScore = firstScore;
      } else if (winner !== home && titleEntities.length >= 2) {
        const firstEntity = titleEntities[0]!;
        if (firstEntity === away) {
          homeScore = secondScore;
          awayScore = firstScore;
        }
      }
    }
    return buildExactScore(home, away, homeScore, awayScore);
  }

  if (titleEntities.length >= 2) {
    return buildExactScore(titleEntities[0]!, titleEntities[1]!, firstScore, secondScore);
  }

  const unresolvedWinner = winner ?? (firstScore === secondScore ? "draw" : null);
  return {
    home: null,
    away: null,
    homeScore: firstScore,
    awayScore: secondScore,
    winner: unresolvedWinner,
    signature: `${unresolvedWinner ?? "unknown"}:${firstScore}-${secondScore}`,
  };
}

function extractTiePolicy(text: string): TiePolicy {
  if (/\b1\s*\/\s*n\b|\btied participants\b|\byes payout\b|\brounded down\b/.test(text)) {
    return "fractional_tie_payout";
  }
  if (/\bmore total wins\b|\bmore total goals\b|\bconceded fewer\b|\balphabetically\b/.test(text)) {
    return "single_winner_tiebreak";
  }
  return null;
}

function extractPropositionTags(
  title: string,
  fullText: string,
  kind: MarketKind,
  matchup: [string, string] | null,
): Set<string> {
  const text = `${title} ${fullText}`;
  const tags = new Set<string>();

  if (kind === "exact_score") tags.add("exact_score");
  if (kind === "advance") tags.add("advance");
  if (kind === "advancement_method") tags.add("advancement_method");
  if (kind === "elimination") tags.add("elimination");
  if (kind === "delay") tags.add("delay");
  if (kind === "spread") tags.add("margin");
  if (kind === "total") {
    tags.add("total");
    extractTotalScopeTags(title, fullText, matchup).forEach((tag) => tags.add(tag));
  }
  if (kind === "winner") tags.add("winner");
  if (kind === "top_scorer") tags.add("top_scorer");
  if (kind === "player_goal") tags.add("player_goals");
  if (kind === "player_assist") tags.add("player_assists");
  if (kind === "player_first_goal") tags.add("first_goal");
  if (kind === "player_start") tags.add("starter");
  if (kind === "both_teams_score") tags.add("both_teams_score");
  if (kind === "no_goal") tags.add("no_goal");

  if (/\b(no goal|no goals|goalless)\b/.test(text)) tags.add("no_goal");
  if (/\bboth teams (?:to )?score\b|\bbtts\b/.test(text)) tags.add("both_teams_score");
  if (/\b(first goalscorer|first goal scorer|score the first goal|records? the first goal)\b/.test(text)) tags.add("first_goal");
  if (/\b(starts?|starter|starting lineup|starting line up)\b/.test(text)) tags.add("starter");
  if (/\bassists?\b/.test(text)) tags.add("player_assists");
  if (/\b(top goalscorer|golden boot|lead .* goals|most goals)\b/.test(text)) tags.add("top_scorer");
  if (/\b(records?|scores?|score)\s+(?:at least\s+)?\d+\+?\s+goals?\b|\b\d+\+\s+goals?\b/.test(text)) {
    tags.add("player_goals");
  }
  if (/\bwins?\s+by\s+(?:more than|at least)?\s*\d+(?:\.\d+)?\s+goals?\b/.test(text)) tags.add("margin");
  if (kind === "advancement_method") {
    if (/\bextra time\b/.test(title) || /\bvia victory in extra time\b/.test(text)) tags.add("method_extra_time");
    if (/\bpenalt(?:y|ies)(?: shootout)?\b|\bshootout\b/.test(title) || /\bvia victory in penalty shootout\b/.test(text)) {
      tags.add("method_penalty_shootout");
    }
    if (/\bregulation time\b/.test(title) || /\bvia victory in regulation time\b/.test(text)) tags.add("method_regulation");
  }

  return tags;
}

function extractTotalScopeTags(
  title: string,
  fullText: string,
  matchup: [string, string] | null,
): Set<string> {
  const tags = new Set<string>();
  const text = `${title} ${fullText}`;
  const subjectTitle = matchup ? stripLeadingMatchup(title, matchup) : title;
  const teamSubjects = new Set<string>();
  const entityPool = new Set<string>([...(matchup ?? []), ...extractEntities(title)]);

  for (const entity of entityPool) {
    const entityPattern = entityRegex(entity);
    const titleTeamTotal = new RegExp(
      `\\b${entityPattern}\\b\\s+(?:(?:first|second)\\s+half\\s+)?(?:o u|over under|over|under)\\s*[0-9]`,
    ).test(subjectTitle);
    const rulesTeamTotal = new RegExp(
      `\\b${entityPattern}\\b\\s+(?:s\\s+)?score(?:s|d)?\\b|\\bbased solely on\\s+${entityPattern}\\b`,
    ).test(text);
    if (titleTeamTotal || rulesTeamTotal) teamSubjects.add(entity);
  }

  if (teamSubjects.size > 0) {
    tags.add("team_total");
    teamSubjects.forEach((entity) => tags.add(`team_total:${entity}`));
    return tags;
  }

  tags.add("match_total");
  return tags;
}

function stripLeadingMatchup(title: string, matchup: [string, string]): string {
  const [first, second] = matchup.map(entityRegex);
  const pattern = new RegExp(
    `^.*?\\b${first}\\b\\s+(?:vs?\\.?|versus|at|@)\\s+\\b${second}\\b\\s*[:.\\-]?\\s*`,
  );
  return title.replace(pattern, "");
}

function extractStages(text: string): Set<string> {
  const stages = new Set<string>();
  if (/\b(round of 16|last 16)\b/.test(text)) stages.add("round_16");
  if (/\bquarter(?:-| )?finals?\b|\bqf\b/.test(text)) stages.add("quarterfinal");
  if (/\bsemi(?:-| )?finals?\b|\bsf\b/.test(text)) stages.add("semifinal");
  if (/\bfinals?\b/.test(text)) stages.add("final");
  return stages;
}

function extractPeriods(text: string): Set<string> {
  const periods = new Set<string>();
  if (/\b(first half|1st half)\b/.test(text)) periods.add("first_half");
  if (/\b(second half|2nd half)\b/.test(text)) periods.add("second_half");
  if (/\b(final score|90 minutes|regulation|entire game|full match|full tournament)\b/.test(text)) periods.add("full_event");
  return periods;
}

function extractScoreWinner(text: string, firstScore: number, secondScore: number): string | "draw" | null {
  if (firstScore === secondScore || /\bdraw\b/.test(text)) return "draw";
  const beforeWins = text.match(/\b([a-z][a-z ]{1,50}?)\s+wins?\s+\d{1,2}\s*-\s*\d{1,2}\b/)?.[1];
  if (!beforeWins) return null;
  return extractEntitiesInOrder(beforeWins)[0] ?? null;
}

function buildExactScore(home: string, away: string, homeScore: number, awayScore: number): ExactScore {
  return {
    home,
    away,
    homeScore,
    awayScore,
    winner: homeScore === awayScore ? "draw" : homeScore > awayScore ? home : away,
    signature: `${home}:${homeScore}:${away}:${awayScore}`,
  };
}

function extractSubjects(title: string, tokenList: string[], matchup: [string, string] | null): Set<string> {
  const subjects = new Set<string>();
  if (matchup) {
    matchup.flatMap(entityTokens).forEach((token) => subjects.add(token));
  }
  for (const token of tokenList) {
    if (!STOP_WORDS.has(token) && !KIND_WORDS.has(token)) subjects.add(token);
  }
  tokenize(title)
    .filter((token) => !STOP_WORDS.has(token) && !KIND_WORDS.has(token))
    .forEach((token) => subjects.add(token));
  return subjects;
}

function extractLine(text: string): number | null {
  const patterns = [
    /\b(?:o u|over under|total|totals|over|under)\s*([0-9]+(?:\.[0-9]+)?)/,
    /\bwins?\s+by\s+(?:more than|at least)?\s*([0-9]+(?:\.[0-9]+)?)\s+goals?\b/,
    /\b([0-9]+(?:\.[0-9]+)?)\s*(?:goals|points|runs|total)\b/,
    /\b(?:spread|handicap|line)\s*(-?[0-9]+(?:\.[0-9]+)?)/,
    /\(\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*\)/,
  ];
  for (const pattern of patterns) {
    const match = text.match(pattern);
    if (!match?.[1]) continue;
    const value = Number(match[1]);
    if (Number.isFinite(value)) return value;
  }
  return null;
}

function matchupCompatibility(a: [string, string] | null, b: [string, string] | null): number {
  if (!a || !b) return 0.3;
  const direct = (entitySimilarity(a[0], b[0]) + entitySimilarity(a[1], b[1])) / 2;
  const swapped = (entitySimilarity(a[0], b[1]) + entitySimilarity(a[1], b[0])) / 2;
  return Math.max(direct, swapped);
}

function kindCompatibility(a: MarketKind, b: MarketKind): number {
  if (a === b) return 1;
  if (a === "generic" || b === "generic") return 0.4;
  if (new Set([a, b]).has("advance") && new Set([a, b]).has("elimination")) return 0.55;
  if (new Set([a, b]).has("draw")) return 0.05;
  if (new Set([a, b]).has("winner") && new Set([a, b]).has("best_host")) return 0.15;
  if (new Set([a, b]).has("winner") && new Set([a, b]).has("host")) return 0.05;
  if (new Set([a, b]).has("winner") && new Set([a, b]).has("regional_winner")) return 0.3;
  if (new Set([a, b]).has("tournament") && new Set([a, b]).has("elimination")) return 0.35;
  if (new Set([a, b]).has("tournament") && new Set([a, b]).has("advance")) return 0.35;
  return 0.25;
}

function exactScoreCompatibility(a: ExactScore | null, b: ExactScore | null): number {
  if (!a && !b) return 0;
  if (!a || !b) return 0.1;
  if (a.signature === b.signature) return 1;
  const sameTeams = a.home && a.away && a.home === b.home && a.away === b.away;
  if (sameTeams && (a.homeScore !== b.homeScore || a.awayScore !== b.awayScore)) return 0;
  if (a.winner && b.winner && a.winner === b.winner && a.homeScore === b.homeScore && a.awayScore === b.awayScore) return 0.8;
  if (a.homeScore === b.homeScore && a.awayScore === b.awayScore && a.winner === b.winner) return 0.65;
  return 0;
}

function lineCompatibility(a: number | null, b: number | null, aKind: MarketKind, bKind: MarketKind): number {
  if (a === null && b === null) return 0.4;
  if (a === null || b === null) return aKind === bKind && (aKind === "total" || aKind === "spread") ? 0 : 0.25;
  if (aKind === "spread" && bKind === "spread") return Math.abs(Math.abs(a) - Math.abs(b)) <= 0.01 ? 1 : 0.15;
  return Math.abs(a - b) <= 0.01 ? 1 : 0.15;
}

function tiePolicyCompatibility(a: TiePolicy, b: TiePolicy): number {
  if (!a && !b) return 0;
  if (!a || !b) return 0.3;
  return a === b ? 1 : 0;
}

function clampIncompatiblePairScore(
  poly: IndexedMarket,
  kalshi: IndexedMarket,
  rawScore: number,
  exactScoreScore: number,
  tiePolicyScore: number,
  entityMatch: boolean,
  competitionMatch: boolean,
): number {
  let score = rawScore;
  if (!domainCompatible(poly.domain, kalshi.domain)) {
    score = Math.min(score, 0.16);
  }
  if (!kindPairCanShareProposition(poly.kind, kalshi.kind, poly.domain, kalshi.domain, entityMatch, competitionMatch)) {
    score = Math.min(score, 0.24);
  }
  if (poly.exactScore && kalshi.exactScore && exactScoreScore < 0.9) {
    score = Math.min(score, 0.12);
  }
  if (oneSidedExactScore(poly, kalshi)) {
    score = Math.min(score, 0.22);
  }
  if (propositionTagsConflict(poly.propositionTags, kalshi.propositionTags)) {
    score = Math.min(score, 0.18);
  }
  if (fixtureConflict(poly, kalshi)) {
    score = Math.min(score, 0.12);
  }
  if (lineConflict(poly, kalshi)) {
    score = Math.min(score, 0.18);
  }
  if (stageConflict(poly, kalshi)) {
    score = Math.min(score, 0.2);
  }
  if (periodConflict(poly.periods, kalshi.periods)) {
    score = Math.min(score, 0.2);
  }
  if (entityRequiredButMissing(poly, kalshi, entityMatch)) {
    score = Math.min(score, 0.22);
  }
  if (poly.tiePolicy && kalshi.tiePolicy && tiePolicyScore === 0) {
    score = Math.min(score, 0.5);
  }
  return score;
}

function oneSidedExactScore(a: IndexedMarket, b: IndexedMarket): boolean {
  return Boolean((a.exactScore && !b.exactScore) || (!a.exactScore && b.exactScore));
}

function propositionTagsConflict(a: Set<string>, b: Set<string>): boolean {
  if (!a.size || !b.size) return false;

  const aTeamTotals = specificTags(a, "team_total:");
  const bTeamTotals = specificTags(b, "team_total:");
  if (a.has("team_total") && b.has("team_total") && aTeamTotals.size && bTeamTotals.size) {
    return !setsIntersect(aTeamTotals, bTeamTotals);
  }
  if ((a.has("team_total") && b.has("match_total")) || (a.has("match_total") && b.has("team_total"))) {
    return true;
  }
  const aMethods = specificTags(a, "method_");
  const bMethods = specificTags(b, "method_");
  if (a.has("advancement_method") && b.has("advancement_method") && aMethods.size && bMethods.size) {
    return !setsIntersect(aMethods, bMethods);
  }

  const shared = [...a].some((tag) => b.has(tag));
  if (shared) return false;

  const hardGroups = [
    "advance",
    "advancement_method",
    "delay",
    "elimination",
    "exact_score",
    "match_total",
    "margin",
    "team_total",
    "total",
    "winner",
    "top_scorer",
    "player_goals",
    "player_assists",
    "first_goal",
    "starter",
    "both_teams_score",
    "no_goal",
  ];
  return hardGroups.some((tag) => a.has(tag)) && hardGroups.some((tag) => b.has(tag));
}

function fixtureConflict(a: IndexedMarket, b: IndexedMarket): boolean {
  if (!isFixtureScoped(a) || !isFixtureScoped(b)) return false;
  if (a.matchup && b.matchup) return matchupCompatibility(a.matchup, b.matchup) < 0.75;
  if (a.matchup && !b.matchup) return !entitiesCoverMatchup(b.structuredTokens, a.matchup);
  if (!a.matchup && b.matchup) return !entitiesCoverMatchup(a.structuredTokens, b.matchup);
  return false;
}

function isFixtureScoped(market: IndexedMarket): boolean {
  if (market.propositionTags.has("match_total") || market.propositionTags.has("team_total")) return true;
  if (market.propositionTags.has("advancement_method") || market.propositionTags.has("delay")) return true;
  return new Set<MarketKind>([
    "exact_score",
    "both_teams_score",
    "no_goal",
    "spread",
    "total",
    "draw",
    "winner",
  ]).has(market.kind);
}

function entitiesCoverMatchup(tokens: Set<string>, matchup: [string, string]): boolean {
  return matchup.every((entity) => tokens.has(`entity:${entity}`));
}

function lineConflict(a: IndexedMarket, b: IndexedMarket): boolean {
  if (a.line === null || b.line === null) return false;
  const lineSensitive = new Set(["spread", "total", "player_goal", "player_assist"]);
  if (!lineSensitive.has(a.kind) && !lineSensitive.has(b.kind)) return false;
  if (a.kind === "spread" && b.kind === "spread") {
    return Math.abs(Math.abs(a.line) - Math.abs(b.line)) > 0.01;
  }
  return Math.abs(a.line - b.line) > 0.01;
}

function stageConflict(a: IndexedMarket, b: IndexedMarket): boolean {
  if (!a.stages.size || !b.stages.size) return false;
  const shared = [...a.stages].some((stage) => b.stages.has(stage));
  if (shared) return false;
  return a.kind === "advance" || b.kind === "advance" || a.kind === "elimination" || b.kind === "elimination";
}

function periodConflict(a: Set<string>, b: Set<string>): boolean {
  if (!a.size || !b.size) return false;
  return ![...a].some((period) => b.has(period));
}

function entityRequiredButMissing(a: IndexedMarket, b: IndexedMarket, entityMatch: boolean): boolean {
  if (entityMatch || matchupCompatibility(a.matchup, b.matchup) >= 0.75) return false;
  const entitySpecificKinds = new Set<MarketKind>([
    "advance",
    "elimination",
    "player_goal",
    "player_assist",
    "player_first_goal",
    "player_start",
    "top_scorer",
    "winner",
    "spread",
  ]);
  return entitySpecificKinds.has(a.kind) && entitySpecificKinds.has(b.kind);
}

function domainCompatible(a: MarketDomain, b: MarketDomain): boolean {
  if (a === b) return true;
  if (a === "generic" || b === "generic") return true;
  return false;
}

function kindPairCanShareProposition(
  a: MarketKind,
  b: MarketKind,
  aDomain: MarketDomain,
  bDomain: MarketDomain,
  entityMatch: boolean,
  competitionMatch: boolean,
): boolean {
  if (a === b) return true;
  if (a === "generic" || b === "generic") return true;
  if (new Set([a, b]).has("advance") && new Set([a, b]).has("elimination")) return true;
  if (
    aDomain === "sports_soccer"
    && bDomain === "sports_soccer"
    && new Set([a, b]).has("tournament")
    && new Set([a, b]).has("winner")
    && entityMatch
    && competitionMatch
  ) {
    return true;
  }
  return false;
}

function closeDateScore(a: number | null, b: number | null): number {
  if (!a || !b) return 0.3;
  const days = Math.abs(a - b) / 86_400_000;
  if (days <= 1) return 1;
  if (days <= 7) return 0.75;
  if (days <= 21) return 0.45;
  if (days <= 45) return 0.25;
  return 0;
}

function tierForScore(score: number): SuggestedCandidate["tier"] {
  if (score >= 0.72) return "strong";
  if (score >= 0.54) return "possible";
  if (score >= 0.38) return "weak";
  return "related";
}

function entitySimilarity(a: string, b: string): number {
  return setSimilarity(new Set(entityTokens(a)), new Set(entityTokens(b)));
}

function setSimilarity(a: Set<string>, b: Set<string>): number {
  if (a.size === 0 || b.size === 0) return 0;
  const shared = [...a].filter((token) => b.has(token)).length;
  return (2 * shared) / (a.size + b.size);
}

function meaningfulSharedTerms(a: Set<string>, b: Set<string>): string[] {
  return [...a].filter((token) =>
    b.has(token)
    && !LOW_SIGNAL_TOKENS.has(token)
    && !COUNTRY_TOKENS.has(token)
    && !/^\d{4}$/.test(token),
  );
}

function sharedPrefixed(a: Set<string>, b: Set<string>, prefix: string): string[] {
  return [...a].filter((token) => token.startsWith(prefix) && b.has(token));
}

function specificTags(tags: Set<string>, prefix: string): Set<string> {
  return new Set([...tags].filter((tag) => tag.startsWith(prefix)));
}

function setsIntersect<T>(a: Set<T>, b: Set<T>): boolean {
  return [...a].some((item) => b.has(item));
}

function entityTokens(value: string): string[] {
  return cleanupEntity(value).split(" ").filter(Boolean);
}

function entityRegex(value: string): string {
  return entityTokens(value).map(escapeRegExp).join("\\s+");
}

function cleanupEntity(value: string): string {
  return tokenize(value)
    .filter((token) => !KIND_WORDS.has(token))
    .join(" ");
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function tokenize(value: string): string[] {
  return normalizeText(value)
    .split(" ")
    .map(normalizeSynonym)
    .filter((token) => token.length > 2 && !STOP_WORDS.has(token));
}

function normalizeText(value: string): string {
  const base = value
    .toLowerCase()
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/\bo\s*\/\s*u\b/g, " o u ")
    .replace(/\b1st\b/g, " first ")
    .replace(/\b2nd\b/g, " second ")
    .replace(/[^a-z0-9@.+:-]+/g, " ")
    .trim();

  return PHRASE_ALIASES.reduce((current, [pattern, replacement]) => current.replace(pattern, replacement), base)
    .replace(/\s+/g, " ")
    .trim();
}

function normalizeSynonym(token: string): string {
  const synonyms: Record<string, string> = {
    america: "usa",
    americans: "usa",
    film: "movie",
    films: "movie",
    eeuu: "usa",
    ganara: "win",
    ganar: "win",
    gana: "win",
    grossed: "gross",
    grosses: "gross",
    grossing: "gross",
    highest: "top",
    revenue: "gross",
    states: "usa",
    united: "usa",
    estadounidense: "usa",
  };

  return synonyms[token] ?? token;
}

function parseEndTime(value: string): number | null {
  if (!value) return null;
  const time = new Date(value).getTime();
  return Number.isNaN(time) ? null : time;
}

function clamp01(value: number): number {
  return Math.max(0, Math.min(1, value));
}
