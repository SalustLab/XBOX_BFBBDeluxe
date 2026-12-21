using System;
using System.Collections.Generic;
using HipHopFile;
using IndustrialPark;
using IndustrialPark.Models;

namespace BfbbConvert
{
    /// <summary>
    /// An ArchiveEditorFunctions that never shows a dialog and never renders.
    ///
    /// The seam is TryCreateAsset: anything Industrial Park cannot rebuild for the
    /// target platform comes back as a byte passthrough (AssetGeneric), and that is
    /// what makes a GameCube -> Xbox save possible headless at all.
    /// </summary>
    public class HeadlessArchive : ArchiveEditorFunctions
    {
        /// <summary>Asset types IP cannot rebuild for another platform, as TYPE:name
        /// pairs. Same nine predicates as GetUnconvertableAssets() (a private method
        /// that formats them into a dialog string), emitted in hport's format.</summary>
        public readonly List<string> Leftover = new List<string>();

        /// <summary>The subset of Leftover that is an AssetGeneric/AssetGenericBase: raw
        /// bytes carried through unconverted. Three routes lead here - a deserializer
        /// that threw (TryCreateAsset below), IP's load-time build test demoting an asset
        /// whose round trip differed (ArchiveEditorFunctions.cs:736, no dialog, no
        /// ParseErrors entry), and CreateAsset choosing a generic on purpose for some
        /// classes (:835, :902, :992-995). Whatever the route, the payload leaves with
        /// its GameCube bytes.</summary>
        public readonly List<string> Generic = new List<string>();

        /// <summary>Same passthroughs by TYPE:assetID. Names can repeat (F15).</summary>
        public readonly List<string> Fallbacks = new List<string>();

        /// <summary>Assets whose deserializer threw, with the exception message.</summary>
        public readonly List<string> ParseErrors = new List<string>();

        /// <summary>Full stack of the first ParseErrors entry. One root cause usually
        /// explains all of them; this is what names it.</summary>
        public string FirstTrace;

        /// <summary>Assets that fail to serialize for the target platform.</summary>
        public readonly List<string> BuildErrors = new List<string>();

        /// <summary>Replacement payloads from every `hport VERB --emit` index (--rwtx,
        /// --sound, --geom, --csn, --text), keyed by assetID - the name predates sound. Not by name: a name is not unique inside an archive, and hb/hb10.HOP
        /// ships two different textures as one, which a name key gave one payload.
        /// Python owns the byte-level transcode because it owns the format facts
        /// (FORMAT.md); the driver only substitutes them. It has to be the driver,
        /// because Python has no HIP/HOP writer, and a re-encode changes payload size,
        /// so offsets, padding and the AHDR all have to move.</summary>
        public readonly Dictionary<uint, byte[]> RwtxOverrides = new Dictionary<uint, byte[]>();

        /// <summary>The flag whose index each override came from. A row substitutes only an
        /// asset of a type its flag emits (FlagTypes), so a wrong id in one index cannot
        /// replace another family's asset: it stays unapplied, and hport's count check fails.</summary>
        public readonly Dictionary<uint, string> OverrideFlag = new Dictionary<uint, string>();

        /// <summary>What each emit writes, measured from the indexes (2026-10-08): --rwtx
        /// RWTX and F75's platform MODLs; --sound SND, SNDS, SNDI; --geom MODL and the clump
        /// and collision JSP (JSPInfo with them); --csn CSN, CTOC; --text TEXT, UI, PIPT, PLAT.</summary>
        private static readonly Dictionary<string, AssetType[]> FlagTypes = new Dictionary<string, AssetType[]>
        {
            { "--rwtx", new[] { AssetType.Texture, AssetType.Model } },
            { "--sound", new[] { AssetType.Sound, AssetType.SoundStream, AssetType.SoundInfo } },
            { "--geom", new[] { AssetType.Model, AssetType.JSP, AssetType.JSPInfo } },
            { "--csn", new[] { AssetType.Cutscene, AssetType.CutsceneTableOfContents } },
            { "--text", new[] { AssetType.Text, AssetType.UserInterface, AssetType.PipeInfoTable, AssetType.Platform } },
        };

        private bool FlagAllows(uint id, AssetType type) =>
            OverrideFlag.TryGetValue(id, out string flag) && Array.IndexOf(FlagTypes[flag], type) >= 0;

        /// <summary>Replaced assetIDs. CollectLeftover removes source edits
        /// rejected by IP's build test after TryCreateAsset returned.</summary>
        public readonly HashSet<uint> Substituted = new HashSet<uint>();

        /// <summary>Build every asset the way BuildHipFile does, so a write failure is
        /// attributable: SetGame (:327), then the AHDR (:330). Save() reports its own
        /// failures through a dialog (:315) and a dialog is not a reason - and for the
        /// reflection-driven SetGame it is not even the cause, which stays in InnerException.</summary>
        public void CheckBuildable()
        {
            foreach (Asset asset in assetDictionary.Values)
            {
                try
                {
                    asset.SetGame(game);
                    asset.BuildAHDR(platform.Endianness());
                }
                catch (Exception ex)
                {
                    string pair = Code(asset.assetType) + ":" + asset.assetName;
                    BuildErrors.Add(pair + ": " + Flatten(ex));
                    if (FirstTrace == null)
                        FirstTrace = pair + Environment.NewLine + ex.ToString();
                }
            }
            BuildErrors.Sort(StringComparer.Ordinal);
        }

        /// <summary>Reflection wraps a property getter's failure: unwrap it, or the reason
        /// reads as "an exception was thrown by the target of an invocation" and nothing else.</summary>
        private static string Flatten(Exception ex)
        {
            var sb = new System.Text.StringBuilder();
            for (Exception e = ex; e != null; e = e.InnerException)
            {
                if (sb.Length > 0)
                    sb.Append(" <- ");
                sb.Append(e.GetType().Name).Append(": ").Append(e.Message);
            }
            return sb.ToString();
        }

        protected override Asset TryCreateAsset(Section_AHDR AHDR, Game game, Endianness endianness,
                                                bool showMessageBox, ref AssetError error)
        {
            // A transcoded RWTX or sound replaces its payload wholesale. Returning it
            // here rather than letting IP parse it is the same passthrough seam as the
            // catch below, pointed at the transcoded classes on purpose: a row that
            // named the wrong id must not replace an asset of any other kind.
            if (IsTranscodable(AHDR.assetType) && FlagAllows(AHDR.assetID, AHDR.assetType)
                && RwtxOverrides.TryGetValue(AHDR.assetID, out byte[] replacement))
            {
                Substituted.Add(AHDR.assetID);
                return new TranscodedAsset(AHDR, game, endianness, replacement);
            }
            // A source edit: the row is the mod's own bytes with a field changed (F83: the
            // moon's colour), so it replaces the source and IP converts it as it would the
            // original - build test included. Python writes no Xbox PLAT (F66's union).
            if (IsSourceEdit(AHDR.assetType) && FlagAllows(AHDR.assetID, AHDR.assetType)
                && RwtxOverrides.TryGetValue(AHDR.assetID, out byte[] edited))
            {
                Substituted.Add(AHDR.assetID);
                AHDR.data = edited;
            }

            try
            {
                return CreateAsset(AHDR, game, endianness);
            }
            catch (Exception ex)
            {
                // Same classification the base implementation uses (:783-794), minus
                // the dialog - which is exactly why this override exists.
                error.reason = AHDR.data.Length == 0 ? ErrorReason.NoData : ErrorReason.Exception;
                error.errorMessage = ex.Message;
                ParseErrors.Add(Code(AHDR.assetType) + ":" + AHDR.ADBG.assetName + ": " + ex.Message);
                if (FirstTrace == null)
                    FirstTrace = ex.ToString();
                return new AssetGeneric(AHDR, game, endianness);
            }
        }

        /// <summary>Run after OpenFile, before Save. Reads the parsed dictionary, so it
        /// reports exactly what the save will write. AssetCount is inherited (:670).</summary>
        public void CollectLeftover()
        {
            foreach (Asset asset in assetDictionary.Values)
            {
                if (asset is TranscodedAsset || !IsUnconvertable(asset))
                    continue;
                string pair = Code(asset.assetType) + ":" + asset.assetName;
                Leftover.Add(pair);
                if (asset is AssetGeneric || asset is AssetGenericBase)
                {
                    Generic.Add(pair);
                    string key = Code(asset.assetType) + ":" + asset.assetID.ToString("X8");
                    Fallbacks.Add(key);
                    if (Substituted.Remove(asset.assetID))
                        BuildErrors.Add(key + ": source edit fell back to AssetGeneric");
                }
            }
            Leftover.Sort(StringComparer.Ordinal);
            Generic.Sort(StringComparer.Ordinal);
            Fallbacks.Sort(StringComparer.Ordinal);
        }

        /// <summary>An AssetGeneric whose bytes are deliberate, so IP's load-time build
        /// test cannot undo the substitution.
        ///
        /// AddAssetToDictionary tests every asset with fast=true: it rebuilds the AHDR
        /// and, when the result differs from the original, replaces the asset with a
        /// fresh AssetGeneric built from the ORIGINAL bytes (:715-740). A substituted
        /// RWTX differs by definition - that is the whole point - so without this flag
        /// the replacement is thrown away silently and the output keeps its GameCube
        /// payload while the run still reports the override as applied. Same flag, same
        /// reason, as the vendor's own AssetPARS (:172).</summary>
        private sealed class TranscodedAsset : AssetGeneric
        {
            public TranscodedAsset(Section_AHDR AHDR, Game game, Endianness endianness,
                                   byte[] data)
                : base(AHDR, game, endianness)
            {
                Data = data;
            }

            public override bool SkipBuildTesting => true;
        }

        /// <summary>The classes hport transcodes: RWTX (`rwtx --emit`); SND, SNDS
        /// and the SNDI table that describes them (`sound --emit`); MODL, the clump
        /// JSP and JSPInfo - the collision table under the same JSP code, re-pointed at
        /// the re-encoded clump (`geom --emit`, FORMAT.md F59). Not BSP, which carries
        /// no native geometry. The cutscene and its table of contents (`csn --emit`,
        /// F60-F64): IP converts the CSN's header, anims and cameras but passes its
        /// sound, JDelta data and visibility through, and has no CTOC class at all.
        /// TEXT, its font.HIP-only includes written inline (`text --emit`, F71). UI, the
        /// pause backdrop as retail's (`text --emit`, F82). PIPT, b106/b109's moon exempt
        /// from fog (`text --emit`, F83).</summary>
        private static bool IsTranscodable(AssetType type) =>
            type == AssetType.Texture ||
            type == AssetType.Sound ||
            type == AssetType.SoundStream ||
            type == AssetType.SoundInfo ||
            type == AssetType.Model ||
            type == AssetType.JSP ||
            type == AssetType.JSPInfo ||
            type == AssetType.Cutscene ||
            type == AssetType.CutsceneTableOfContents ||
            type == AssetType.Text ||
            type == AssetType.UserInterface ||
            type == AssetType.PipeInfoTable;

        /// <summary>The types whose row replaces the source and is converted by IP:
        /// PLAT, the moon's fixed fog colour (`text --emit`, F83).</summary>
        private static bool IsSourceEdit(AssetType type) =>
            type == AssetType.Platform;

        private static bool IsUnconvertable(Asset asset) =>
            asset.assetType == AssetType.SoundInfo ||
            asset is AssetSound ||
            asset is AssetGeneric ||
            asset is AssetGenericBase ||
            asset is DynaGeneric ||
            asset is AssetJSP ||
            asset is AssetJSP_INFO ||
            asset is AssetMODL ||
            asset is AssetRWTX;

        /// <summary>hport reads the four raw type bytes out of the file; IP writes
        /// GetCode().PadRight(4) (Section_AHDR.cs:77), so this reproduces them exactly.</summary>
        public static string Code(AssetType type) => type.GetCode().PadRight(4);

        /// <summary>Save() writes PLAT and PFLG from these fields, not from the
        /// `platform` field (Section_PLAT / Section_PFLG SetListBytes), so setting
        /// platform alone would leave a GameCube header on an Xbox payload.</summary>
        public void SetXboxHeader()
        {
            if (PACK == null || PACK.PLAT == null || PACK.PFLG == null)
                throw new InvalidOperationException("archive has no PLAT/PFLG section to retarget");
            PACK.PLAT.targetPlatform = "XB";
            PACK.PLAT.targetPlatformName = "Xbox";
            PACK.PFLG.flags = 0x022A002E;
        }
    }
}
