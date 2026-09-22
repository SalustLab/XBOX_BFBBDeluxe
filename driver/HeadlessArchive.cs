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

        /// <summary>The subset of Leftover that is a generic passthrough because
        /// building failed, rather than because the type is known non-convertible.
        /// These are the assets whose payload may not survive the platform change.</summary>
        public readonly List<string> Generic = new List<string>();

        /// <summary>Assets whose deserializer threw, with the exception message.</summary>
        public readonly List<string> ParseErrors = new List<string>();

        /// <summary>Full stack of the first ParseErrors entry. One root cause usually
        /// explains all of them; this is what names it.</summary>
        public string FirstTrace;

        /// <summary>Assets that fail to serialize for the target platform.</summary>
        public readonly List<string> BuildErrors = new List<string>();

        /// <summary>Build every asset the way BuildHipFile does, so a write failure is
        /// attributable: SetGame (:327), then the AHDR (:330). Save() reports its own
        /// failures through a dialog (:313) and a dialog is not a reason - and for the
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
                if (!IsUnconvertable(asset))
                    continue;
                string pair = Code(asset.assetType) + ":" + asset.assetName;
                Leftover.Add(pair);
                if (asset is AssetGeneric || asset is AssetGenericBase)
                    Generic.Add(pair);
            }
            Leftover.Sort(StringComparer.Ordinal);
            Generic.Sort(StringComparer.Ordinal);
        }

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
