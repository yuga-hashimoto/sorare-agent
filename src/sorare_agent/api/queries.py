"""Verified Sorare GraphQL queries, subscriptions, and mutations.

Every root field, argument, and type name in this module has been verified
against schema/schema.graphql (SHA-256 recorded in schema/schema.sha256)
and docs/sorare_api_notes.md.
"""

from __future__ import annotations

# --- Market & Config Queries (Verified against Config / TokenRoot / FootballRoot) ---

CONFIG_QUERY = """
query ConfigQuery {
  config {
    exchangeRate {
      id
      time
      rates
    }
    marketFeeRateBasisPoints
    secondaryMarketMinimumFee {
      eurCents
      wei
      lamport
      referenceCurrency
    }
    secondaryMarketPaymentFeeRates {
      paymentMethod
      currency
      feeBasisPoints
    }
  }
}
"""

LIVE_SINGLE_SALE_OFFERS_QUERY = """
query LiveSingleSaleOffers($first: Int, $last: Int, $after: String, $before: String, $playerSlug: String, $updatedAfter: ISO8601DateTime, $sport: Sport = FOOTBALL) {
  tokens {
    liveSingleSaleOffers(first: $first, last: $last, after: $after, before: $before, playerSlug: $playerSlug, updatedAfter: $updatedAfter, sport: $sport) {
      pageInfo {
        hasNextPage
        hasPreviousPage
        startCursor
        endCursor
      }
      nodes {
        id
        receiverSide {
          amounts {
            eurCents
            usdCents
            gbpCents
            wei
            lamport
            referenceCurrency
          }
        }
        senderSide {
          anyCards {
            assetId
            slug
            rarityTyped
            seasonYear
            inSeasonEligible
            anyPlayer {
              slug
              displayName
            }
            anyTeam {
              slug
              name
            }
          }
        }
      }
    }
  }
}
"""

LIVE_AUCTIONS_QUERY = """
query LiveAuctions($first: Int = 20, $after: String, $sport: Sport = FOOTBALL) {
  tokens {
    liveAuctions(first: $first, after: $after, sport: $sport) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        id
        open
        cancelled
        currency
        currentPrice
        minNextBid
        endDate
        bestBid {
          amounts {
            eurCents
            usdCents
            gbpCents
            wei
            lamport
            referenceCurrency
          }
        }
        anyCards {
          assetId
          slug
          rarityTyped
          seasonYear
          inSeasonEligible
          anyPositions
          anyPlayer {
            slug
            displayName
          }
          anyTeam {
            slug
            name
          }
        }
      }
    }
  }
}
"""

PLAYER_TOKEN_PRICES_QUERY = """
query PlayerTokenPrices($playerSlug: String!, $rarity: Rarity!, $seasonEligibility: SeasonEligibility!, $first: Int = 20, $from: ISO8601DateTime) {
  tokens {
    tokenPrices(playerSlug: $playerSlug, rarity: $rarity, seasonEligibility: $seasonEligibility, first: $first, from: $from) {
      id
      date
      amounts {
        eurCents
        usdCents
        gbpCents
        wei
        lamport
        referenceCurrency
      }
      card {
        slug
        inSeasonEligible
      }
      deal {
        __typename
        ... on TokenOffer {
          type
        }
      }
    }
  }
}
"""

PLAYER_FLOOR_QUERY = """
query PlayerFloor($playerSlug: String!, $rarity: Rarity!, $inSeason: Boolean) {
  anyPlayer(slug: $playerSlug) {
    slug
    lowestPriceAnyCard(rarity: $rarity, inSeason: $inSeason) {
      slug
      inSeasonEligible
      liveSingleSaleOffer {
        id
        receiverSide {
          amounts {
            eurCents
            usdCents
            gbpCents
            wei
            lamport
            referenceCurrency
          }
        }
      }
    }
  }
}
"""

# --- Gameplay / So5 Queries (Verified against FootballRoot / So5Root / CurrentUser) ---

MY_OWNED_CARDS_QUERY = """
query MyOwnedCards($first: Int = 25, $after: String, $rarities: [Rarity!] = [limited]) {
  football {
    allCards(ownedByMe: true, rarities: $rarities, first: $first, after: $after) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        slug
        assetId
        rarityTyped
        seasonYear
        inSeasonEligible
        positionTyped
        power
        xp
        grade
        sealed
        player {
          slug
          displayName
          age
          playingStatus
          averageScore(type: LAST_FIFTEEN_SO5_AVERAGE_SCORE)
          nextClassicFixtureProjectedScore
          activeClub {
            slug
            domesticLeague {
              slug
            }
          }
          activeInjuries {
            id
          }
          activeSuspensions {
            id
          }
          nextGame {
            id
            date
          }
        }
      }
    }
  }
}
"""

UPCOMING_SO5_LEADERBOARDS_QUERY = """
query UpcomingSo5Leaderboards($first: Int = 20, $after: String, $rarities: [So5LeaderboardRarity!]) {
  so5 {
    upcomingLeaderboardsPaginated(first: $first, after: $after, rarities: $rarities) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        id
        slug
        displayName
        rarityType
        mainRarityType
        powerCap
        teamsCap
        cutOffDate
        canCompose { value }
        so5Fixture {
          slug
          gameWeek
          startDate
          endDate
          cutOffDate
          aasmState
        }
        rules {
          rarities
          age {
            max
            min
          }
          sameActiveClub {
            max
          }
          sumOfAverageScores
          leagues {
            slug
          }
        }
      }
    }
  }
}
"""

# --- Subscriptions (Verified against type Subscription) ---

SUBSCRIPTION_ANY_CARD_UPDATED = """
subscription OnAnyCardUpdated($rarities: [Rarity!], $sports: [Sport!]) {
  anyCardWasUpdated(rarities: $rarities, sports: $sports) {
    eventType
    card {
      assetId
      slug
      rarityTyped
    }
  }
}
"""

SUBSCRIPTION_TOKEN_OFFER_UPDATED = """
subscription OnTokenOfferUpdated($sports: [Sport!]) {
  tokenOfferWasUpdated(sports: $sports) {
    id
    status
    type
    receiverSide {
      amounts {
        eurCents
        wei
        lamport
        referenceCurrency
      }
    }
    senderSide {
      anyCards {
        assetId
        slug
        rarityTyped
      }
    }
  }
}
"""

SUBSCRIPTION_TOKEN_AUCTION_UPDATED = """
subscription OnTokenAuctionUpdated($sports: [Sport!]) {
  tokenAuctionWasUpdated(sports: $sports) {
    id
    open
    cancelled
    endDate
    bestBid {
      amounts {
        eurCents
        wei
        lamport
        referenceCurrency
      }
    }
    anyCards {
      assetId
      slug
      rarityTyped
    }
  }
}
"""

# --- Trading Mutations (2-step Prepare -> Sign -> Execute, Verified in schema.graphql) ---

AUTHORIZATION_REQUEST_FRAGMENT = """
fragment AuthorizationRequestFields on AuthorizationRequest {
  fingerprint
  status
  request {
    __typename
    ... on SolanaTokenTransferAuthorizationRequest {
      assetId
      expirationTimestamp
      leafIndex
      merkleTreeAddress
      nonce
      originator
      receiverAddress
      senderAddress
      transferProxyProgramAddress
    }
    ... on SolanaBankTransferAuthorizationRequest {
      amount
      authority
      bankProgramAddress
      expirationTimestamp
      feeAmount
      nonce
      originator
      receiverAddress
      senderAddress
    }
    ... on EthereumBankTransferAuthorizationRequest {
      amount
      contractAddress
      deadline
      feeAmount
      proxyAddress
      receiverAddress
      salt
      senderAddress
    }
  }
}
"""

PREPARE_BID_MUTATION = (
    AUTHORIZATION_REQUEST_FRAGMENT
    + """
mutation PrepareBid($input: prepareBidInput!) {
  prepareBid(input: $input) {
    authorizations {
      ...AuthorizationRequestFields
    }
    errors {
      message
    }
  }
}
"""
)

BID_MUTATION = """
mutation Bid($input: bidInput!) {
  bid(input: $input) {
    tokenBid {
      id
    }
    errors {
      message
    }
  }
}
"""

PREPARE_OFFER_MUTATION = (
    AUTHORIZATION_REQUEST_FRAGMENT
    + """
mutation PrepareOffer($input: prepareOfferInput!) {
  prepareOffer(input: $input) {
    authorizations {
      ...AuthorizationRequestFields
    }
    errors {
      message
    }
  }
}
"""
)

CREATE_SINGLE_SALE_OFFER_MUTATION = """
mutation CreateSingleSaleOffer($input: createSingleSaleOfferInput!) {
  createSingleSaleOffer(input: $input) {
    tokenOffer {
      id
    }
    errors {
      message
    }
  }
}
"""

PREPARE_ACCEPT_OFFER_MUTATION = (
    AUTHORIZATION_REQUEST_FRAGMENT
    + """
mutation PrepareAcceptOffer($input: prepareAcceptOfferInput!) {
  prepareAcceptOffer(input: $input) {
    authorizations {
      ...AuthorizationRequestFields
    }
    errors {
      message
    }
  }
}
"""
)

ACCEPT_OFFER_MUTATION = """
mutation AcceptOffer($input: acceptOfferInput!) {
  acceptOffer(input: $input) {
    tokenOffer {
      id
    }
    errors {
      message
    }
  }
}
"""

CANCEL_OFFER_MUTATION = """
mutation CancelOffer($input: cancelOfferInput!) {
  cancelOffer(input: $input) {
    tokenOffer {
      id
    }
    errors {
      message
    }
  }
}
"""

# --- So5 Lineup Mutations (Verified in schema.graphql; JWT only, NOT OAuth) ---

CREATE_OR_UPDATE_SO5_LINEUP_MUTATION = """
mutation CreateOrUpdateSo5Lineup($input: createOrUpdateSo5LineupInput!) {
  createOrUpdateSo5Lineup(input: $input) {
    so5Lineup {
      id
      name
      draft
      confirmable
    }
    errors {
      message
    }
  }
}
"""

CONFIRM_SO5_LINEUPS_MUTATION = """
mutation ConfirmSo5Lineups($input: confirmSo5LineupsInput!) {
  confirmSo5Lineups(input: $input) {
    so5Lineups {
      id
      name
      draft
    }
    errors {
      message
    }
  }
}
"""
