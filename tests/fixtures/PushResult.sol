pragma solidity 0.4.25;

library SafeMath {
    function sub(uint256 a, uint256 b) internal pure returns (uint256) {
        return a - b;
    }
}

contract EggStorage {
    using SafeMath for uint256;

    struct Egg {
        uint256[2] parents;
        uint8 dragonType;
    }

    Egg[] eggs;

    function push(uint256[2] _parents, uint8 _dragonType) public returns (uint256 id) {
        Egg memory _egg = Egg(_parents, _dragonType);
        id = eggs.push(_egg).sub(1);
    }
}
